from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from model_library import ModelLibraryStore, ModelPoolStore
from pydantic import ValidationError
from se_contracts.model_pool import local_model_pool_path, resolve_model_pool_store_path

from .adapters.base import AdapterRegistry, build_adapter_registry
from .delta_rfc import apply_tier_a_local_delta, bump_spec_version, compute_deterministic_diff_summary
from .live_chat import LiveEmitter, safe_emit, synthesize_discussion_from_session
from .plain_language import build_reader_payload, humanize_text, short_text
from .runtime_config import load_angle_deck, load_pillar_angle_decks
from .schemas import (
    CanonFactEntry,
    DeliberationError,
    DeliberationSession,
    DeliberationStage,
    DeltaRfcInput,
    DeliverableDraft,
    FusionCheckResult,
    HumanNote,
    PillarIdeationState,
    PillarName,
    PitchAlignment,
    Step0FormInput,
    Step0Boundary,
    AuditIssue,
    Step4AuditReport,
    Step2State,
    SystemNodeFill,
    WorldSceneFill,
)
from .state_store import DeliberationStateStore, utc_now_iso
from .step0_boundary import ALL_PILLARS, run_step0_boundary
from .step1_ideation import draw_and_screen_pillar_cards, run_step1_fusion_check, run_step1_tray_fusion_check
from .step2_skeleton import (
    REVIEWER_ROLES,
    decide_pile_a_item,
    draft_skeleton_and_run_roundtable,
    merge_and_verify_skeleton,
    resolve_pile_b_conflict,
    retry_reviewer_review,
)
from .step3_tree_fill import generate_whole_table_echoes, run_step3_tree_fill, tree_reduce
from .step4_auditor import run_step4_audit
from .step5_handoff import build_director_review_summary, freeze_handoff_bundle


def _load_demo_canon_fixture(project_id: str) -> List[CanonFactEntry]:
    """Load optional demo canon from an external static fixture (never runtime data)."""
    path = Path(__file__).resolve().parents[1] / "fixtures" / "canon" / "demo_canon.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get(str(project_id or "").strip().lower()) if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    out: List[CanonFactEntry] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        try:
            out.append(CanonFactEntry(**item))
        except ValidationError:
            continue
    return out


def _default_canon_for_project(
    project_id: str,
    seed_idea: str,
    *,
    fixture_demo: bool = True,
) -> List[CanonFactEntry]:
    """Build initial canon; optional demo fixture canon requires explicit fixture/demo mode.

    ``create_project`` passes ``fixture_demo`` only for mock/demo runs or when
    config explicitly enables ``fixture_demo_canon``. Production projects only
    get the generic seed-derived canon.
    """
    if fixture_demo:
        demo = _load_demo_canon_fixture(project_id)
        if demo:
            return demo
    clean_seed = " ".join(seed_idea.split()).strip().rstrip("。.;；")
    if len(clean_seed) > 240:
        clean_seed = clean_seed[:240].rstrip("，,、；;：:") + "…"
    return [
        CanonFactEntry(
            canon_id="CANON-CORE-01",
            category="world_rule",
            name="种子核心不变量",
            immutable_facts=[f"围绕「{clean_seed}」，核心体验、胜负条件与范围边界以种子定义为准；不得派生与种子冲突的失败、代价或额外系统。"],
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
        self.fixture_demo_canon = bool(config.get("fixture_demo_canon", False))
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
        self.model_library = ModelLibraryStore(state_root / "_model_library.json")
        # 默认无白名单截断：实时扫描本机全部可用网关（Magpie / Ollama / LM Studio）与本地 CLI。
        mp_cfg = config.get("model_pool") if isinstance(config.get("model_pool"), dict) else {}
        pool_path = resolve_model_pool_store_path(
            state_root,
            self.base_dir,
            mp_cfg.get("settings_path") or mp_cfg.get("path"),
        )
        if pool_path == local_model_pool_path() and not pool_path.is_file():
            legacy_pool = state_root / "_model_pool.json"
            if legacy_pool.is_file():
                try:
                    pool_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(legacy_pool, pool_path)
                except OSError as exc:
                    logging.getLogger(__name__).warning(
                        "Failed to migrate legacy model pool %s -> %s: %s",
                        legacy_pool, pool_path, exc,
                    )
        self.model_pool = ModelPoolStore(
            pool_path,
            auto_discover=bool(mp_cfg.get("auto_discover", not force_mock)),
            allow_cli=bool(mp_cfg.get("auto_discover_allow_cli", True)),
            exclude_expensive=bool(mp_cfg.get("exclude_expensive", False)),
            allow_non_magpie=bool(mp_cfg.get("auto_discover_allow_non_magpie", True)),
        )
        self.store = DeliberationStateStore(state_root, memory_root)
        self.pillar_angle_decks = load_pillar_angle_decks(deck_path)
        self.regular_angles, self.wildcard_angles = load_angle_deck(deck_path)
        self._lock = threading.RLock()
        self._prefetch_lock = threading.Lock()
        self._prefetch_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="step1-prefetch")
        self._prefetch_cache: Dict[str, Tuple[Tuple[Any, ...], Future[PillarIdeationState]]] = {}
        self._pending_delta_reasons: Dict[str, Dict[str, str]] = {}
        self._failover_lock = threading.Lock()
        self._failover_observers_lock = threading.Lock()
        self._active_failover_observers: List[Callable[[Dict[str, Any]], None]] = []
        self._step3_progress_lock = threading.Lock()
        self._step3_progress: Dict[str, Dict[str, Any]] = {}
        self._step3_threads: Dict[str, threading.Thread] = {}
        # Decoupled: L1 never imports L2 orchestrator internals; Studio may inject L2's QA-only registry.
        self._orch_registry: Any = None
        self.registry.set_failover_handler(self._handle_runtime_model_failover)
        self.registry.add_failover_listener(self._on_registry_failover)

    def _resolve_path(self, raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (self.base_dir / p)

    # ------------------------------------------------------------------
    # 会话校验 / 乐观并发控制（CAS）基础能力
    # ------------------------------------------------------------------
    def _validate_session(
        self,
        session: DeliberationSession,
        *,
        error_code: str = "ERR_SESSION_SCHEMA_INVALID",
        message: str = "会话数据未通过 schema 校验，已拒绝落盘。",
    ) -> DeliberationSession:
        """落盘前统一重校验，防止坏字段写入后导致 session 永久无法加载（SUP-10）。"""
        try:
            validated = DeliberationSession.model_validate(session.model_dump(mode="json", warnings=False))
        except ValidationError as exc:
            details = {
                "errors": [
                    {
                        "loc": [str(x) for x in e.get("loc", ())],
                        "msg": str(e.get("msg", "")),
                        "type": str(e.get("type", "")),
                    }
                    for e in exc.errors(include_url=False)
                ]
            }
            raise DeliberationError(error_code, message, details) from exc
        return validated

    def _save_session(self, session: DeliberationSession) -> None:
        self._validate_session(session)
        self.store.save_session(session)

    def _append_event(
        self,
        session: DeliberationSession,
        event_type: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self._validate_session(session)
        return self.store.append_event(session, event_type, payload=payload)

    @staticmethod
    def _session_token(session: DeliberationSession) -> str:
        """对会话完整内容做确定性指纹，用于提交时的乐观并发校验。"""
        blob = json.dumps(session.model_dump(mode="json", warnings=False), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _require_unchanged(
        self,
        fresh: DeliberationSession,
        expected_token: str,
        project_id: str,
    ) -> None:
        actual_token = self._session_token(fresh)
        if actual_token != expected_token:
            raise DeliberationError(
                "ERR_CONCURRENT_MODIFICATION",
                f"项目 {project_id} 在长任务执行期间已被其他操作修改，本次提交已中止以避免覆盖。",
                {
                    "project_id": project_id,
                    "actual_seq": int(fresh.last_event_seq or 0),
                    "expected_session_sha256": expected_token,
                    "actual_session_sha256": actual_token,
                },
            )

    def is_mock_mode(self) -> bool:
        return self.registry.force_mock

    def get_agent_settings(self) -> Dict[str, Any]:
        return self.registry.get_settings_snapshot()

    def update_agent_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._clear_step1_prefetch()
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

    def get_model_pool(self, *, refresh: bool = False) -> Dict[str, Any]:
        return self.model_pool.get_snapshot(refresh=refresh)

    def refresh_model_pool(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body = payload or {}
        custom_eps = body.get("custom_endpoints") if isinstance(body.get("custom_endpoints"), list) else None
        allow_cli = body.get("allow_cli") if isinstance(body.get("allow_cli"), bool) else None
        exclude_expensive = body.get("exclude_expensive") if isinstance(body.get("exclude_expensive"), bool) else None
        allow_non_magpie = body.get("allow_non_magpie") if isinstance(body.get("allow_non_magpie"), bool) else None
        with self._lock:
            if allow_cli is not None:
                self.model_pool.auto_discover_allow_cli = allow_cli
            if exclude_expensive is not None:
                self.model_pool.auto_discover_exclude_expensive = exclude_expensive
            if allow_non_magpie is not None:
                self.model_pool.auto_discover_allow_non_magpie = allow_non_magpie
            return self.model_pool.refresh_local_models(
                custom_endpoints=custom_eps,
                save=True,
                allow_cli=allow_cli,
                exclude_expensive=exclude_expensive,
                allow_non_magpie=allow_non_magpie,
            )

    def preview_model_pool(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """无副作用实时预演策略/单模型/勾选变化后的三层 Agent 分配方案。"""
        from model_library import normalize_pool_entry, resolve_all_layer_routing

        body = payload or {}
        with self._lock:
            strategy = str(body.get("strategy") or self.model_pool.strategy)
            if strategy not in ("free_diverse", "speed_first", "cli_first", "single_model"):
                strategy = self.model_pool.strategy
            single_model_id = (
                str(body.get("single_model_id")).strip()
                if isinstance(body.get("single_model_id"), str)
                else self.model_pool.single_model_id
            )
            overrides = (
                {str(k): str(v).strip() for k, v in body["overrides"].items() if str(v).strip()}
                if isinstance(body.get("overrides"), dict)
                else dict(self.model_pool.overrides)
            )
            if isinstance(body.get("models"), list):
                preview_models = [normalize_pool_entry(m) for m in body["models"] if isinstance(m, dict)]
            else:
                preview_models = list(self.model_pool.models)
            all_routing, diag = resolve_all_layer_routing(
                preview_models,
                strategy=strategy,
                single_model_id=single_model_id,
                overrides=overrides,
            )
            return {
                "strategy": strategy,
                "single_model_id": single_model_id,
                "overrides": overrides,
                "all_routing": all_routing,
                "routing_by_layer": {
                    "deliberation": [r for r in all_routing if r["layer"] == "deliberation"],
                    "orchestrator": [r for r in all_routing if r["layer"] == "orchestrator"],
                    "execution": [r for r in all_routing if r["layer"] == "execution"],
                },
                "diagnostics": diag,
            }

    def apply_model_pool(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            snap = self.model_pool.update(payload)
            self._clear_step1_prefetch()
            has_live = self.model_pool.has_enabled_live_models()
            req_force_mock = payload.get("force_mock")
            explicit_force_mock = bool(req_force_mock) if req_force_mock is not None else None
            effective_force_mock = (
                explicit_force_mock if explicit_force_mock is not None else (not has_live)
            )
            if not has_live and effective_force_mock is False:
                effective_force_mock = True

            raw_layers = payload.get("layers")
            target_layers = (
                {str(x) for x in raw_layers}
                if isinstance(raw_layers, list) and raw_layers
                else {"deliberation", "orchestrator"}
            )
            applied: Dict[str, Any] = {"effective_mock": effective_force_mock}

            if "deliberation" in target_layers:
                delib_agents = self.model_pool.expand_deliberation_agents()
                delib_payload: Dict[str, Any] = {
                    "agents": delib_agents,
                    "force_mock": effective_force_mock,
                    # Only an explicit caller request persists the mode preference;
                    # derived mock (empty pool / hard lock) stays in-memory.
                    "persist_mode": explicit_force_mock is not None,
                }
                self.registry.apply_settings(delib_payload)
                applied["deliberation"] = len(delib_agents)

            if "orchestrator" in target_layers and self._orch_registry is not None:
                orch_agents = self.model_pool.expand_orchestrator_workers()
                orch_payload: Dict[str, Any] = {
                    "agents": orch_agents,
                    "force_mock": effective_force_mock,
                    "persist_mode": explicit_force_mock is not None,
                }
                self._orch_registry.apply_settings(orch_payload)
                applied["orchestrator"] = len(orch_agents)

            snap["applied"] = applied
            return snap

    def sync_model_pool_gateway(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.refresh_model_pool(payload)

    def probe_model_pool(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """批量实测模型池内模型连通性，并将结果持久化到 _model_pool.json。"""
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime, timezone

        body = payload or {}
        req_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
        only_enabled = bool(body.get("only_enabled", True))
        disable_failed = bool(body.get("disable_failed", False))
        try:
            api_timeout = max(5, min(60, int(body.get("api_timeout_sec") or 20)))
        except (TypeError, ValueError):
            api_timeout = 20
        try:
            cli_timeout = max(10, min(90, int(body.get("cli_timeout_sec") or 45)))
        except (TypeError, ValueError):
            cli_timeout = 45

        with self._lock:
            id_filter = {str(x).strip() for x in req_ids if str(x).strip()} if req_ids else None
            targets = []
            for m in self.model_pool.models:
                if (m.get("modality") or "chat") != "chat" or m.get("adapter") == "mock":
                    continue
                if id_filter is not None:
                    if m.get("id") not in id_filter:
                        continue
                elif only_enabled and not m.get("enabled"):
                    continue
                targets.append(dict(m))

        def _probe_one(m: Dict[str, Any]) -> Dict[str, Any]:
            is_cli = m.get("adapter") == "cli"
            res = self.test_agent_connection({
                "adapter": m.get("adapter"),
                "provider": m.get("provider"),
                "runtime": m.get("runtime"),
                "model": m.get("model") or ("default" if is_cli else ""),
                "api_base": m.get("api_base") or "",
                "api_key_env": m.get("api_key_env") or "",
                **({"api_key": m["api_key"]} if m.get("api_key") else {}),
                "timeout_sec": cli_timeout if is_cli else api_timeout,
            })
            return {
                "id": m["id"],
                "ok": bool(res.get("ok")),
                "latency_sec": round(float(res.get("latency_sec") or 0.0), 3),
                "error_message": str(res.get("error_message") or "").strip()[:240],
            }

        results: List[Dict[str, Any]] = []
        if targets:
            with ThreadPoolExecutor(max_workers=min(6, len(targets))) as ex:
                results = list(ex.map(_probe_one, targets))

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        by_id = {r["id"]: r for r in results}
        ok_cnt = 0
        fail_cnt = 0
        disabled_cnt = 0
        with self._lock:
            for m in self.model_pool.models:
                r = by_id.get(m.get("id"))
                if r is None:
                    continue
                if r["ok"]:
                    m["probe_status"] = "ok"
                    m["probe_error"] = ""
                    ok_cnt += 1
                else:
                    m["probe_status"] = "fail"
                    m["probe_error"] = r["error_message"]
                    fail_cnt += 1
                    if disable_failed and m.get("enabled"):
                        m["enabled"] = False
                        disabled_cnt += 1
                m["probe_latency_sec"] = r["latency_sec"]
                m["probed_at"] = now_iso
            self.model_pool._save()
            snap = self.model_pool.get_snapshot(refresh=False)
        snap["probe_summary"] = {
            "probed": len(results),
            "ok": ok_cnt,
            "fail": fail_cnt,
            "disabled": disabled_cnt,
            "probed_at": now_iso,
            "results": results,
        }
        return snap

    def get_model_library(self) -> Dict[str, Any]:
        from .adapters.cli_adapter import detect_local_runtimes
        from model_library import resolve_visual_polish_model
        from se_contracts.model_pool import PoolModeError

        snap = self.model_library.get_snapshot()
        resolved_vc = None
        for source in (self.model_library, self.model_pool):
            if source is None:
                continue
            try:
                cand = resolve_visual_polish_model(source, allow_cli=False)
                if isinstance(cand, dict):
                    resolved_vc = {k: v for k, v in cand.items() if k != "api_key"}
                    break
            except PoolModeError:
                continue
        if resolved_vc is not None:
            snap["visual_craft_resolved"] = resolved_vc
        snap["local_env"] = detect_local_runtimes()
        return snap

    def update_model_library(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            snap = self.model_library.update(payload)
            layers = payload.get("apply_layers")
            if isinstance(layers, list) and layers:
                snap["applied"] = self.apply_model_library(
                    layers=[str(x) for x in layers],
                    force_mock=payload.get("force_mock"),
                )
            return snap

    def apply_model_library(
        self,
        *,
        layers: Optional[List[str]] = None,
        force_mock: Optional[bool] = None,
    ) -> Dict[str, Any]:
        target_layers = set(layers or ["deliberation", "orchestrator"])
        applied: Dict[str, Any] = {}
        with self._lock:
            if "deliberation" in target_layers:
                self._clear_step1_prefetch()
                delib_agents = self.model_library.expand_deliberation_agents()
                delib_payload: Dict[str, Any] = {"agents": delib_agents}
                if force_mock is not None:
                    delib_payload["force_mock"] = bool(force_mock)
                elif any(str(a.get("adapter") or "").lower() == "mock" for a in delib_agents):
                    # Mock slots require mock mode; keep it in-memory only.
                    delib_payload["force_mock"] = True
                    delib_payload["persist_mode"] = False
                self.registry.apply_settings(delib_payload)
                applied["deliberation"] = len(delib_payload["agents"])
            if "orchestrator" in target_layers and self._orch_registry is not None:
                orch_agents = self.model_library.expand_orchestrator_workers()
                orch_payload: Dict[str, Any] = {"agents": orch_agents}
                if force_mock is not None:
                    orch_payload["force_mock"] = bool(force_mock)
                elif any(str(a.get("adapter") or "").lower() == "mock" for a in orch_agents):
                    orch_payload["force_mock"] = True
                    orch_payload["persist_mode"] = False
                self._orch_registry.apply_settings(orch_payload)
                applied["orchestrator"] = len(orch_payload["agents"])
        return applied

    def _angles_for_pillar(self, pillar: PillarName) -> Tuple[List[Any], List[Any]]:
        """返回指定维度专属的 (regular_angles, wildcard_angles)，确保四维度视角池完全解耦。"""
        if pillar in self.pillar_angle_decks:
            return self.pillar_angle_decks[pillar]
        return self.regular_angles, self.wildcard_angles

    def get_meta(self) -> Dict[str, Any]:
        pillar_counts = {
            p: {"regular": len(rw[0]), "wildcard": len(rw[1]), "total": len(rw[0]) + len(rw[1])}
            for p, rw in self.pillar_angle_decks.items()
        }
        return {
            "mode": "mock" if self.is_mock_mode() else "live",
            "adapters": self.registry.describe(),
            "angle_deck": {
                "regular_count": len(self.regular_angles),
                "wildcard_count": len(self.wildcard_angles),
                "regular_names": [a.name for a in self.regular_angles],
                "wildcard_names": [a.name for a in self.wildcard_angles],
                "pillar_counts": pillar_counts,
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

    def delete_project(self, project_id: str) -> Dict[str, Any]:
        """安全删除单层项目状态（幂等；不存在返回 deleted=False）。"""
        pid = str(project_id or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", pid) or ".." in pid:
            raise DeliberationError(
                "ERR_SCHEMA_INVALID",
                f"非法 project_id: {project_id!r}",
                {"project_id": pid, "http_status": 400},
            )
        cache_existed = False
        with self._lock:
            with self._prefetch_lock:
                entry = self._prefetch_cache.pop(pid, None)
                if entry is not None:
                    cache_existed = True
                    try:
                        entry[1].cancel()
                    except Exception:
                        pass
            if self._pending_delta_reasons.pop(pid, None) is not None:
                cache_existed = True
            with self._step3_progress_lock:
                if self._step3_progress.pop(pid, None) is not None:
                    cache_existed = True
                self._step3_threads.pop(pid, None)
        result = self.store.delete_project(pid)
        return {
            "ok": True,
            "project_id": pid,
            "deleted": bool(result.get("deleted") or cache_existed),
            "warnings": list(result.get("warnings") or []),
        }

    def _make_live_emitter(
        self,
        *,
        project_id: Optional[str] = None,
        stream_id: Optional[str] = None,
    ) -> Tuple[LiveEmitter, List[Dict[str, Any]]]:
        channels: List[str] = []
        if stream_id:
            channels.append(stream_id)
        if project_id:
            channels.append(f"project:{project_id}")
        recorded: List[Dict[str, Any]] = []

        def _emit(msg: Dict[str, Any]) -> None:
            out = self.store.broadcast_live(
                channels,
                msg,
                persist_project_id=project_id if project_id else None,
            )
            if not project_id and out.get("kind") in ("message", "phase"):
                recorded.append(out)

        return _emit, recorded

    def get_discussion_history(self, project_id: str) -> List[Dict[str, Any]]:
        persisted = self.store.read_discussion_chat(project_id)
        if persisted:
            sess = self.get_session(project_id)
            reader = build_reader_payload(sess)
            out: List[Dict[str, Any]] = []
            for msg in persisted:
                item = dict(msg)
                if isinstance(item.get("text"), str):
                    item["text"] = humanize_text(item["text"], reader=reader)
                out.append(item)
            return out
        sess = self.get_session(project_id)
        return synthesize_discussion_from_session(sess)

    # ------------------------------------------------------------------
    # Step 0 + 自动进入 Step 1A/1B（发第一柱手牌）
    # ------------------------------------------------------------------
    def create_project(self, form: Step0FormInput, *, stream_id: Optional[str] = None) -> DeliberationSession:
        emit, pending_msgs = self._make_live_emitter(stream_id=stream_id)
        try:
            # SUP-12：Step0 模型调用与首柱抽牌在锁外执行，锁内仅做状态落盘与 CAS 合并。
            boundary = run_step0_boundary(form, self.registry, emit=emit)
            with self._lock:
                # 防止纯中文同名项目或重复 ID 静默覆写旧 session.json 与串写 events.jsonl
                orig_pid = boundary.project_id
                if self.store.session_path(orig_pid).exists() or self.store.events_path(orig_pid).exists():
                    base_pid = orig_pid[:43].rstrip("-_") or "proj"
                    for _ in range(32):
                        candidate = f"{base_pid}-{secrets.token_hex(2)}"
                        if (
                            not self.store.session_path(candidate).exists()
                            and not self.store.events_path(candidate).exists()
                        ):
                            boundary = boundary.model_copy(update={"project_id": candidate})
                            logging.getLogger(__name__).warning(
                                "检测到已存在项目标识 %r，新项目自动避让为 %r 以免覆写旧会话。",
                                orig_pid,
                                candidate,
                            )
                            break
                    else:
                        raise DeliberationError(
                            "ERR_PROJECT_ID_CONFLICT",
                            f"项目标识 '{orig_pid}' 已存在且自动生成唯一后缀失败。",
                        )
                now = utc_now_iso()
                session = DeliberationSession(
                    project_id=boundary.project_id,
                    project_name=boundary.project_name or boundary.project_id,
                    spec_version="v1.0.0",
                    stage=DeliberationStage.STEP0_BOUNDARY,
                    created_at=now,
                    updated_at=now,
                    boundary=boundary,
                    canon_entries=_default_canon_for_project(
                        boundary.project_id,
                        boundary.seed_idea,
                        fixture_demo=self.is_mock_mode() or self.fixture_demo_canon,
                    ),
                )
                for pre_msg in pending_msgs:
                    self.store.broadcast_live([], pre_msg, persist_project_id=boundary.project_id)
                emit, _ = self._make_live_emitter(project_id=boundary.project_id, stream_id=stream_id)

                self._append_event(
                    session,
                    "STEP0_BOUNDARY_LOCKED",
                    payload={
                        "input_mode": boundary.input_mode,
                        "scope_tier": boundary.scope_tier,
                        "lead_pillars": boundary.lead_pillars,
                        "ideation_mode": boundary.ideation_mode,
                        "target_dev_hours": boundary.target_dev_hours,
                    },
                )
                first_pillar = boundary.lead_pillars[0]
                reg_ang, wild_ang = self._angles_for_pillar(first_pillar)
                checkpoint_token = self._session_token(session)
                boundary_copy = boundary.model_copy(deep=True)

            # 立即抽第一主导支柱的手牌（1A + 1B），记录已见视角避免后续轮次重复
            p_state = draw_and_screen_pillar_cards(
                boundary_copy,
                first_pillar,
                regular_angles=reg_ang,
                wildcard_angles=wild_ang,
                registry=self.registry,
                reroll_count=0,
                seen_angle_ids=[],
                emit=emit,
            )
            with self._lock:
                fresh = self.get_session(boundary.project_id)
                self._require_unchanged(fresh, checkpoint_token, boundary.project_id)
                session = fresh
                session.pillar_states = [p_state]
                session.active_pillar_index = 0
                session.active_draw_pillar = first_pillar
                session.draft_round = 1
                session.seen_angle_ids = [c.angle_id for c in p_state.cards if c.angle_id != "REF-00"]
                session.stage = DeliberationStage.STEP1_CARD_PICK
                self._append_event(
                    session,
                    "STEP1_CARDS_DRAWN",
                    payload={
                        "pillar": first_pillar,
                        "total_drawn": len(p_state.cards),
                        "destroyed_red": p_state.destroyed_red_ids,
                    },
                )
                self._save_session(session)
                self._schedule_step1_prefetch(session)
                return session
        finally:
            safe_emit(emit, "lead_designer", "", kind="done", step="step1", text="")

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

    def _enter_step2_pipeline(self, session: DeliberationSession, *, emit: Optional[LiveEmitter] = None) -> DeliberationSession:
        """
        Step 2 起草 + 圆桌入口的容错事务：
        1. 先把「全部维度已锁定」检查点落盘，后续任何模型失败都不会回滚已锁维度；
        2. 单评审员失败由 step2 层记录为 failed_reviewers（可单独重试），不再抛异常回滚整轮；
        3. 起草/流程级异常写入 STEP2_PIPELINE_FAILED 事件 + 聊天消息 + step2.last_error 并落盘。

        SUP-12：模型调用（起草 + 圆桌）在全局锁外基于快照执行，提交时再取锁做 CAS，
        避免长任务期间阻塞设置/其它项目写操作；并发冲突时返回明确错误而不是覆盖。
        """
        project_id = session.project_id
        with self._lock:
            fresh = self.get_session(project_id)
            self._require_unchanged(fresh, self._session_token(session), project_id)
            session = fresh
            session.step2 = Step2State()
            session.stage = DeliberationStage.STEP2_SKELETON_REVIEW
            self._save_session(session)
            checkpoint_token = self._session_token(session)
            if session.boundary is None:
                msg = "缺少 Step 0 边界，无法起草骨架。"
                session.step2.last_error = f"[ERR_STEP0_MISSING] {msg}"
                self._append_event(
                    session,
                    "STEP2_PIPELINE_FAILED",
                    payload={"error_code": "ERR_STEP0_MISSING", "message": msg},
                )
                safe_emit(emit, "lead_designer", "", kind="message", step="step2", text=f"骨架起草失败：{msg}", tag="流程中断")
                self._save_session(session)
                return session
            boundary_copy = session.boundary.model_copy(deep=True)
            pillar_states_copy = [ps.model_copy(deep=True) for ps in session.pillar_states]
            human_directives = self._open_human_note_texts(session)

        # 锁外执行 LLM 起草 + 圆桌盲审（可能耗时数十秒至数百秒）
        draft_error: Optional[Tuple[str, str]] = None
        new_step2: Optional[Step2State] = None
        try:
            new_step2 = draft_skeleton_and_run_roundtable(
                boundary_copy,
                pillar_states_copy,
                self.registry,
                human_directives=human_directives,
                emit=emit,
            )
        except Exception as exc:
            draft_error = (
                str(getattr(exc, "code", "ERR_STEP2_PIPELINE_FAILED") or "ERR_STEP2_PIPELINE_FAILED"),
                str(getattr(exc, "message", "") or exc),
            )

        with self._lock:
            fresh = self.get_session(project_id)
            self._require_unchanged(fresh, checkpoint_token, project_id)
            session = fresh
            if draft_error is not None:
                code, msg = draft_error
                session.step2 = Step2State(last_error=f"[{code}] {msg}")
                session.stage = DeliberationStage.STEP2_SKELETON_REVIEW
                self._append_event(
                    session,
                    "STEP2_PIPELINE_FAILED",
                    payload={"error_code": code, "message": msg},
                )
                safe_emit(
                    emit,
                    "lead_designer",
                    "",
                    kind="message",
                    step="step2",
                    text=f"骨架起草/圆桌流程中断：{msg}",
                    tag="流程中断",
                )
                self._save_session(session)
                return session
            assert new_step2 is not None
            session.step2 = new_step2
            self._mark_human_notes_applied(session, "评审方案起草")
            session.stage = DeliberationStage.STEP2_SKELETON_REVIEW
            failed = list(session.step2.failed_reviewers)
            for role in failed:
                self._append_event(
                    session,
                    "STEP2_REVIEWER_FAILED",
                    payload={
                        "reviewer_role": role,
                        "error": session.step2.review_errors.get(role, ""),
                        "retryable": True,
                    },
                )
            if failed:
                self._append_event(
                    session,
                    "STEP2_REVIEW_INCOMPLETE",
                    payload={
                        "failed_reviewers": failed,
                        "succeeded_reviewers": [s.reviewer_role for s in session.step2.submissions],
                    },
                )
            else:
                self._append_event(
                    session,
                    "STEP2_SKELETON_AND_TRIAGE_READY",
                    payload={
                        "pile_a_count": len(session.step2.pile_a_proposals),
                        "pile_b_count": len(session.step2.pile_b_conflicts),
                    },
                )
            self._save_session(session)
            return session

    def _clear_step1_prefetch(self, project_id: Optional[str] = None) -> None:
        with self._prefetch_lock:
            if project_id is None:
                for _, fut in self._prefetch_cache.values():
                    fut.cancel()
                self._prefetch_cache.clear()
            else:
                entry = self._prefetch_cache.pop(project_id, None)
                if entry is not None:
                    entry[1].cancel()

    def _step1_prefetch_key(
        self,
        project_id: str,
        pillar: PillarName,
        next_reroll_count: int,
        seen_angle_ids: List[str],
        upstream_sum: str,
    ) -> Tuple[Any, ...]:
        return (project_id, pillar, next_reroll_count, tuple(seen_angle_ids), upstream_sum)

    def _schedule_step1_prefetch(self, session: DeliberationSession) -> None:
        """
        用户阅读当前 6 张牌的间隙，在后台静默预抽下一批同维度随机牌（每项目最多缓存 1 批）：
        - 仅在非 Mock 的真实模型模式下启用，绝不干扰单元测试确定性；
        - 用户点「随机 Roll」时若已预取完成则 <50ms 瞬出，若进行中则直接复用正在跑的请求。
        """
        if self.is_mock_mode() or os.environ.get("STEP1_DISABLE_PREFETCH", "").strip() == "1":
            return
        if session.boundary is None or session.stage != DeliberationStage.STEP1_CARD_PICK:
            return
        try:
            cur = self._active_pillar_state(session)
        except Exception:
            return
        if cur.locked:
            return
        upstream_list, upstream_sum = self._build_upstream_locked_pillars(session)
        next_reroll = cur.reroll_count + 1
        seen_copy = list(cur.seen_angle_ids)
        key = self._step1_prefetch_key(session.project_id, cur.pillar, next_reroll, seen_copy, upstream_sum)

        with self._prefetch_lock:
            existing = self._prefetch_cache.get(session.project_id)
            if existing is not None and existing[0] == key and not existing[1].cancelled():
                return
            if existing is not None:
                existing[1].cancel()
            boundary_copy = session.boundary.model_copy(deep=True)
            pillar_copy = cur.pillar
            pillar_offset = session.active_pillar_index
            tray_copy = [c.model_copy(deep=True) for c in cur.tray_cards]
            reg_ang, wild_ang = self._angles_for_pillar(pillar_copy)

            def _job() -> PillarIdeationState:
                return draw_and_screen_pillar_cards(
                    boundary_copy,
                    pillar_copy,
                    regular_angles=reg_ang,
                    wildcard_angles=wild_ang,
                    registry=self.registry,
                    reroll_count=next_reroll,
                    pillar_offset=pillar_offset,
                    upstream_pillar_summary=upstream_sum,
                    upstream_locked_pillars=upstream_list,
                    seen_angle_ids=seen_copy,
                    tray_cards=tray_copy,
                )

            fut = self._prefetch_executor.submit(_job)
            self._prefetch_cache[session.project_id] = (key, fut)

    def warm_step1_prefetch(self, project_id: str) -> None:
        """供 HTTP 读取详情接口触发轻量预热：仅在真实模式且当前处于 Step 1 选牌时静默预抽下一批。"""
        if self.is_mock_mode() or os.environ.get("STEP1_DISABLE_PREFETCH", "").strip() == "1":
            return
        # 长耗时模型调用期间引擎锁会被持有，只读详情接口不应跟着阻塞：拿不到锁就跳过预热
        if not self._lock.acquire(blocking=False):
            return
        try:
            sess = self.store.load_session(project_id)
            if sess is not None:
                self._schedule_step1_prefetch(sess)
        except Exception:
            pass
        finally:
            self._lock.release()

    def step1_reroll(self, project_id: str, *, stream_id: Optional[str] = None) -> DeliberationSession:
        """在当前维度内随机 Roll 下一批未见视角卡片：优先命中后台预取瞬出，保留融合区并持续承接前置定调。"""
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        try:
            with self._lock:
                session = self.get_session(project_id)
                if session.boundary is None:
                    raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
                cur = self._active_pillar_state(session)
                self._ensure_active_tray(session, cur)
                base_token = self._session_token(session)
                upstream_list, upstream_sum = self._build_upstream_locked_pillars(session)
                boundary_copy = session.boundary.model_copy(deep=True)
                pillar_copy = cur.pillar
                next_reroll = cur.reroll_count + 1
                pillar_offset = session.active_pillar_index
                seen_copy = list(cur.seen_angle_ids)
                tray_copy = [c.model_copy(deep=True) for c in cur.tray_cards]
                reg_ang, wild_ang = self._angles_for_pillar(pillar_copy)

                key = self._step1_prefetch_key(project_id, pillar_copy, next_reroll, seen_copy, upstream_sum)
                prefetched_fut: Optional[Future[PillarIdeationState]] = None
                with self._prefetch_lock:
                    entry = self._prefetch_cache.pop(project_id, None)
                    if entry is not None:
                        if entry[0] == key and not entry[1].cancelled():
                            prefetched_fut = entry[1]
                        else:
                            entry[1].cancel()

            # 在锁外等待预取或实时发牌，避免 Roll 期间阻塞其他只读/状态接口
            new_state: Optional[PillarIdeationState] = None
            if prefetched_fut is not None:
                if not prefetched_fut.done():
                    safe_emit(emit, "card_pool:0", "", kind="typing", step="step1", text="正在整理下一批预备点子…")
                try:
                    new_state = prefetched_fut.result()
                except Exception:
                    new_state = None

            if new_state is None:
                new_state = draw_and_screen_pillar_cards(
                    boundary_copy,
                    pillar_copy,
                    regular_angles=reg_ang,
                    wildcard_angles=wild_ang,
                    registry=self.registry,
                    reroll_count=next_reroll,
                    pillar_offset=pillar_offset,
                    upstream_pillar_summary=upstream_sum,
                    upstream_locked_pillars=upstream_list,
                    seen_angle_ids=seen_copy,
                    tray_cards=tray_copy,
                    emit=emit,
                )
            else:
                titles = "、".join(f"《{c.title}》" for c in new_state.cards[:4])
                safe_emit(emit, "card_pool:0", "", kind="message", step="step1", text=f"新一批灵感已换好：{titles} 等 {len(new_state.cards)} 张。", tag="换牌完成")

            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                cur = self._active_pillar_state(session)
                self._ensure_active_tray(session, cur)
                new_state.tray_cards = [c.model_copy(deep=True) for c in cur.tray_cards]
                new_state.fusion_check = cur.fusion_check
                new_state.selected_main_id = cur.selected_main_id
                new_state.selected_sub_ids = list(cur.selected_sub_ids)

                session.pillar_states[session.active_pillar_index] = new_state
                session.draft_round += 1
                self._sync_session_mirror(session, new_state)
                session.stage = DeliberationStage.STEP1_CARD_PICK
                self._append_event(
                    session,
                    "STEP1_REROLLED",
                    payload={"pillar": cur.pillar, "reroll_count": new_state.reroll_count, "destroyed_red": new_state.destroyed_red_ids},
                )
                self._save_session(session)
                self._schedule_step1_prefetch(session)
                return session
        finally:
            safe_emit(emit, "card_pool:0", "", kind="done", step="step1", text="")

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
            self._append_event(
                session,
                "STEP1_TRAY_ADDED",
                payload={"card_id": target.card_id, "pillar": target.pillar, "title": target.title},
            )

            if not deal_next:
                self._sync_session_mirror(session, cur)
                session.stage = DeliberationStage.STEP1_CARD_PICK
                self._save_session(session)
                return session

            base_token = self._session_token(session)
            upstream_list, upstream_sum = self._build_upstream_locked_pillars(session)
            boundary_copy = session.boundary.model_copy(deep=True)
            pillar = cur.pillar
            next_reroll = cur.reroll_count + 1
            pillar_offset = session.active_pillar_index
            seen_copy = list(cur.seen_angle_ids)
            tray_copy = [c.model_copy(deep=True) for c in cur.tray_cards]
            reg_ang, wild_ang = self._angles_for_pillar(pillar)

        # 锁外发下一批牌
        new_state = draw_and_screen_pillar_cards(
            boundary_copy,
            pillar,
            regular_angles=reg_ang,
            wildcard_angles=wild_ang,
            registry=self.registry,
            reroll_count=next_reroll,
            pillar_offset=pillar_offset,
            upstream_pillar_summary=upstream_sum,
            upstream_locked_pillars=upstream_list,
            seen_angle_ids=seen_copy,
            tray_cards=tray_copy,
        )
        with self._lock:
            session = self.get_session(project_id)
            self._require_unchanged(session, base_token, project_id)
            session.pillar_states[session.active_pillar_index] = new_state
            session.draft_round += 1
            self._sync_session_mirror(session, new_state)
            session.stage = DeliberationStage.STEP1_CARD_PICK
            self._save_session(session)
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
                self._append_event(session, "STEP1_TRAY_REMOVED", payload={"pillar": cur.pillar, "card_id": card_id})
                self._save_session(session)
            return session

    def step1_tray_fuse(
        self,
        project_id: str,
        *,
        card_ids: List[str],
        primary_card_id: Optional[str] = None,
        stream_id: Optional[str] = None,
    ) -> Tuple[DeliberationSession, FusionCheckResult]:
        """对本维度融合区中勾选的卡片执行本维度专属融合检验并合成定调预览。"""
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        try:
            with self._lock:
                session = self.get_session(project_id)
                cur = self._active_pillar_state(session)
                self._ensure_active_tray(session, cur)
                upstream_list, _ = self._build_upstream_locked_pillars(session)
                base_token = self._session_token(session)
                tray_copy = [c.model_copy(deep=True) for c in cur.tray_cards]
                pillar_label = cur.pillar
                human_directives = self._open_human_note_texts(session)
                scope_tier = session.boundary.scope_tier if session.boundary is not None else ""
            # 锁外执行融合检验模型调用
            res = run_step1_tray_fusion_check(
                tray_copy,
                selected_card_ids=card_ids,
                registry=self.registry,
                pillar_label=pillar_label,
                upstream_locked_pillars=upstream_list,
                primary_card_id=primary_card_id,
                human_directives=human_directives,
                scope_tier=scope_tier,
                emit=emit,
            )
            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                cur = self._active_pillar_state(session)
                self._ensure_active_tray(session, cur)
                cur.fusion_check = res
                cur.selected_main_id = res.primary_card_id or (res.selected_card_ids[0] if res.selected_card_ids else None)
                cur.selected_sub_ids = [cid for cid in res.selected_card_ids if cid != cur.selected_main_id]
                self._sync_session_mirror(session, cur)
                self._mark_human_notes_applied(session, "卡片融合定调")
                self._append_event(
                    session,
                    "STEP1_TRAY_FUSION_CHECKED",
                    payload={
                        "pillar": cur.pillar,
                        "fusion_mode": res.fusion_mode,
                        "primary": res.primary_card_id,
                        "selected": res.selected_card_ids,
                        "overall": res.overall,
                    },
                )
                self._save_session(session)
                return session, res
        finally:
            safe_emit(emit, "feasibility_and_fusion_judge", "", kind="done", step="step1", text="")

    def step1_tray_commit(
        self,
        project_id: str,
        *,
        card_ids: List[str],
        next_pillar: Optional[PillarName] = None,
        primary_card_id: Optional[str] = None,
        stream_id: Optional[str] = None,
    ) -> DeliberationSession:
        """
        锁定当前维度融合区选定的 1~4 张卡：
        - 若还有下一优先维度（或用户显式指定了加选的 next_pillar），则自动将当前已锁定的所有维度作为上游上下文天然录入下一维度，发下一维度的首轮随机牌；
        - 若全部维度均已锁定，则自动进入 Step 2 方案评审。
        """
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        try:
            fusion_result: Optional[FusionCheckResult] = None
            chosen_copy: List[Any] = []
            fusion_pillar_label = ""
            fusion_primary = primary_card_id
            fusion_scope_tier = ""
            next_state: Optional[PillarIdeationState] = None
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

                pool_map: Dict[str, Any] = {c.card_id: c for c in cur.cards}
                for c in cur.tray_cards:
                    pool_map[c.card_id] = c
                chosen_cards = [pool_map[cid] for cid in clean_ids if cid in pool_map]
                if len(chosen_cards) != len(clean_ids):
                    raise DeliberationError("ERR_STEP1_CARD_NOT_FOUND", "融合区中存在未找到的卡片 ID。")

                f_res = cur.fusion_check
                primary_changed = primary_card_id and f_res is not None and f_res.primary_card_id != primary_card_id
                needs_fusion = f_res is None or set(f_res.selected_card_ids) != set(clean_ids) or bool(primary_changed)
                base_token = self._session_token(session)
                human_directives = self._open_human_note_texts(session)
                if needs_fusion:
                    chosen_copy = [c.model_copy(deep=True) for c in chosen_cards]
                    fusion_pillar_label = cur.pillar
                    fusion_scope_tier = session.boundary.scope_tier if session.boundary is not None else ""

            if needs_fusion:
                # 锁外执行融合检验模型调用
                fusion_result = run_step1_tray_fusion_check(
                    chosen_copy,
                    selected_card_ids=list(dict.fromkeys(card_ids)),
                    registry=self.registry,
                    pillar_label=fusion_pillar_label,
                    upstream_locked_pillars=upstream_list,
                    primary_card_id=fusion_primary,
                    human_directives=human_directives,
                    scope_tier=fusion_scope_tier,
                    emit=emit,
                )

            checkpoint_token: Optional[str] = None
            checkpoint_session: Optional[DeliberationSession] = None
            resolved_next: Optional[PillarName] = None
            next_idx = 0
            all_upstream: List[Dict[str, Any]] = []
            all_upstream_sum = ""
            boundary_copy: Optional[Step0Boundary] = None
            prev_recent_angles: List[str] = []
            reg_ang: List[Any] = []
            wild_ang: List[Any] = []

            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                if session.boundary is None:
                    raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
                cur = self._active_pillar_state(session)
                self._ensure_active_tray(session, cur)
                clean_ids = list(dict.fromkeys(card_ids))
                # 只有本轮真正重跑了融合检验（带入了发言）才把 OPEN 发言标为已带入；
                # 否则发言留给紧接其后的 Step 2 起草 / 合稿消费，避免被无声吞掉。
                if needs_fusion:
                    self._mark_human_notes_applied(session, "卡片融合定调")
                pool_map = {c.card_id: c for c in cur.cards}
                for c in cur.tray_cards:
                    pool_map[c.card_id] = c
                chosen_cards = [pool_map[cid] for cid in clean_ids if cid in pool_map]
                if len(chosen_cards) != len(clean_ids):
                    raise DeliberationError("ERR_STEP1_CARD_NOT_FOUND", "融合区中存在未找到的卡片 ID。")
                f_res = fusion_result if needs_fusion else cur.fusion_check
                if f_res is None:
                    raise DeliberationError("ERR_STEP1_NOT_FUSED", "请先完成融合检验后再锁定。")
                if needs_fusion:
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

                cur.selected_main_id = f_res.primary_card_id or chosen_cards[0].card_id
                cur.selected_sub_ids = [c.card_id for c in chosen_cards if c.card_id != cur.selected_main_id]
                cur.locked_cards = [c.model_copy(deep=True) for c in chosen_cards]
                cur.locked = True
                cur.locked_summary = (
                    f"「{f_res.synthesized_title}」{f_res.synthesized_pitch}"
                    if f_res.synthesized_pitch
                    else " + ".join(f"「{c.title}({c.angle_name})」" for c in chosen_cards)
                )

                self._append_event(
                    session,
                    "STEP1_PILLAR_LOCKED",
                    payload={
                        "pillar": cur.pillar,
                        "locked_summary": cur.locked_summary,
                        "selected_cards": [{"card_id": c.card_id, "title": c.title} for c in chosen_cards],
                        "constraints": auto_cons,
                    },
                )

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
                    # 检查点：先持久化当前维度已锁定状态（事件 seq 也一并落盘），后续抽下一维度失败也不丢本次锁定
                    self._save_session(session)
                    checkpoint_token = self._session_token(session)
                    all_upstream, all_upstream_sum = self._build_upstream_locked_pillars(
                        session, up_to_index=next_idx
                    )
                    prev_recent_angles = [c.angle_id for c in cur.cards if c.angle_id != "REF-00"]
                    reg_ang, wild_ang = self._angles_for_pillar(resolved_next)
                    boundary_copy = session.boundary.model_copy(deep=True)
                else:
                    session.pillar_states = [ps for ps in session.pillar_states if ps.locked]
                    session.active_pillar_index = max(0, len(session.pillar_states) - 1)
                    self._sync_session_mirror(session, cur)
                    self._append_event(
                        session,
                        "STEP1_TRAY_COMMITTED",
                        payload={
                            "locked_pillars": [
                                {"pillar": ps.pillar, "summary": ps.locked_summary} for ps in session.pillar_states
                            ],
                            "constraints": session.draft_constraints,
                        },
                    )
                    self._clear_step1_prefetch(project_id)
                    checkpoint_session = session

            if resolved_next is not None:
                # 锁外抽取下一维度首轮牌
                assert boundary_copy is not None
                try:
                    next_state = draw_and_screen_pillar_cards(
                        boundary_copy,
                        resolved_next,
                        regular_angles=reg_ang,
                        wildcard_angles=wild_ang,
                        registry=self.registry,
                        reroll_count=0,
                        pillar_offset=next_idx,
                        upstream_pillar_summary=all_upstream_sum,
                        upstream_locked_pillars=all_upstream,
                        seen_angle_ids=[],
                        avoid_angle_ids=prev_recent_angles,
                        tray_cards=[],
                        emit=emit,
                    )
                except Exception as exc:
                    code = str(getattr(exc, "code", "ERR_STEP1_NEXT_PILLAR_FAILED") or "ERR_STEP1_NEXT_PILLAR_FAILED")
                    msg = str(getattr(exc, "message", "") or exc)
                    with self._lock:
                        session = self.get_session(project_id)
                        assert checkpoint_token is not None
                        self._require_unchanged(session, checkpoint_token, project_id)
                        self._append_event(
                            session,
                            "STEP1_NEXT_PILLAR_FAILED",
                            payload={"next_pillar": resolved_next, "error_code": code, "message": msg},
                        )
                        safe_emit(
                            emit,
                            "lead_designer",
                            "",
                            kind="message",
                            step="step1",
                            text=f"承接下一维度「{resolved_next}」抽牌失败：{msg}",
                            tag="流程中断",
                        )
                        self._save_session(session)
                    raise
                with self._lock:
                    session = self.get_session(project_id)
                    assert checkpoint_token is not None
                    self._require_unchanged(session, checkpoint_token, project_id)
                    if next_idx < len(session.pillar_states):
                        session.pillar_states[next_idx] = next_state
                        session.pillar_states = session.pillar_states[: next_idx + 1]
                    else:
                        session.pillar_states.append(next_state)
                    session.active_pillar_index = next_idx
                    self._sync_session_mirror(session, next_state)
                    session.stage = DeliberationStage.STEP1_CARD_PICK
                    self._append_event(
                        session,
                        "STEP1_CARDS_DRAWN",
                        payload={
                            "pillar": resolved_next,
                            "total_drawn": len(next_state.cards),
                            "inherited_pillars": [u["pillar"] for u in all_upstream],
                        },
                    )
                    self._clear_step1_prefetch(project_id)
                    self._save_session(session)
                    self._schedule_step1_prefetch(session)
                    return session

            assert checkpoint_session is not None
            return self._enter_step2_pipeline(checkpoint_session, emit=emit)
        finally:
            safe_emit(emit, "lead_designer", "", kind="done", step="step1", text="")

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
            self._append_event(
                session,
                "STEP1_PILLAR1_UNLOCKED" if target_index == 0 else "STEP1_PILLAR_UNLOCKED",
                payload={"pillar": target.pillar, "target_index": target_index},
            )
            self._clear_step1_prefetch(project_id)
            self._save_session(session)
            self._schedule_step1_prefetch(session)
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
            base_token = self._session_token(session)
            cur_copy = cur.model_copy(deep=True)
            human_directives = self._open_human_note_texts(session)
            scope_tier = session.boundary.scope_tier if session.boundary is not None else ""
        # 锁外执行融合检验模型调用
        result = run_step1_fusion_check(
            cur_copy,
            main_card_id=main_card_id,
            sub_card_ids=sub_card_ids,
            registry=self.registry,
            human_directives=human_directives,
            scope_tier=scope_tier,
        )
        with self._lock:
            session = self.get_session(project_id)
            self._require_unchanged(session, base_token, project_id)
            cur = self._active_pillar_state(session)
            cur.selected_main_id = main_card_id
            cur.selected_sub_ids = [cid for cid in sub_card_ids if cid != main_card_id]
            cur.fusion_check = result
            self._mark_human_notes_applied(session, "卡片融合定调")
            if result.overall == "INCOMPATIBLE":
                session.stage = DeliberationStage.STEP1_CARD_PICK
            else:
                session.stage = DeliberationStage.STEP1_FUSION_CONFIRM
            self._append_event(
                session,
                "STEP1_FUSION_CHECKED",
                payload={"pillar": cur.pillar, "selected": result.selected_card_ids, "overall": result.overall},
            )
            self._save_session(session)
            return session, result

    def step1_confirm_pillar(
        self,
        project_id: str,
        *,
        confirmed_constraints: Optional[List[str]] = None,
    ) -> DeliberationSession:
        emit, _ = self._make_live_emitter(project_id=project_id)
        try:
            next_pillar: Optional[PillarName] = None
            next_idx = 0
            checkpoint_token: Optional[str] = None
            checkpoint_session: Optional[DeliberationSession] = None
            all_upstream: List[Dict[str, Any]] = []
            all_upstream_sum = ""
            prev_recent_angles: List[str] = []
            reg_ang: List[Any] = []
            wild_ang: List[Any] = []
            boundary_copy: Optional[Step0Boundary] = None
            next_state: Optional[PillarIdeationState] = None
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
                self._append_event(
                    session,
                    "STEP1_PILLAR_LOCKED",
                    payload={"pillar": cur.pillar, "locked_summary": cur.locked_summary},
                )

                next_idx = session.active_pillar_index + 1
                if next_idx < len(session.boundary.lead_pillars):
                    next_pillar = session.boundary.lead_pillars[next_idx]
                    # 检查点：先落盘当前维度锁定结果与事件 seq，避免下一维度抽牌失败时丢失本次锁定
                    self._save_session(session)
                    checkpoint_token = self._session_token(session)
                    all_upstream, all_upstream_sum = self._build_upstream_locked_pillars(
                        session, up_to_index=next_idx
                    )
                    prev_recent_angles = [c.angle_id for c in cur.cards if c.angle_id != "REF-00"]
                    reg_ang, wild_ang = self._angles_for_pillar(next_pillar)
                    boundary_copy = session.boundary.model_copy(deep=True)
                else:
                    # 全部主导支柱锁定 → 先落盘检查点，再自动进入 Step 2A-0/2A/2B/2C 起草骨架与圆桌盲审分拣
                    checkpoint_session = session

            if next_pillar is not None:
                assert boundary_copy is not None
                try:
                    next_state = draw_and_screen_pillar_cards(
                        boundary_copy,
                        next_pillar,
                        regular_angles=reg_ang,
                        wildcard_angles=wild_ang,
                        registry=self.registry,
                        reroll_count=0,
                        pillar_offset=next_idx,
                        upstream_pillar_summary=all_upstream_sum,
                        upstream_locked_pillars=all_upstream,
                        seen_angle_ids=[],
                        avoid_angle_ids=prev_recent_angles,
                        tray_cards=[],
                        emit=emit,
                    )
                except Exception as exc:
                    code = str(getattr(exc, "code", "ERR_STEP1_NEXT_PILLAR_FAILED") or "ERR_STEP1_NEXT_PILLAR_FAILED")
                    msg = str(getattr(exc, "message", "") or exc)
                    with self._lock:
                        session = self.get_session(project_id)
                        assert checkpoint_token is not None
                        self._require_unchanged(session, checkpoint_token, project_id)
                        self._append_event(
                            session,
                            "STEP1_NEXT_PILLAR_FAILED",
                            payload={"next_pillar": next_pillar, "error_code": code, "message": msg},
                        )
                        safe_emit(
                            emit,
                            "lead_designer",
                            "",
                            kind="message",
                            step="step1",
                            text=f"承接下一维度「{next_pillar}」抽牌失败：{msg}",
                            tag="流程中断",
                        )
                        self._save_session(session)
                    raise
                with self._lock:
                    session = self.get_session(project_id)
                    assert checkpoint_token is not None
                    self._require_unchanged(session, checkpoint_token, project_id)
                    session.pillar_states.append(next_state)
                    session.active_pillar_index = next_idx
                    self._sync_session_mirror(session, next_state)
                    session.stage = DeliberationStage.STEP1_CARD_PICK
                    self._append_event(
                        session,
                        "STEP1_CARDS_DRAWN",
                        payload={"pillar": next_pillar, "total_drawn": len(next_state.cards)},
                    )
                    self._save_session(session)
                    return session

            assert checkpoint_session is not None
            return self._enter_step2_pipeline(checkpoint_session, emit=emit)
        finally:
            safe_emit(emit, "lead_designer", "", kind="done", step="step1", text="")

    # ------------------------------------------------------------------
    # Step 2 · 失败恢复：重试骨架起草 / 单独重试未完成的评审员
    # ------------------------------------------------------------------
    def step2_retry_draft(self, project_id: str, *, stream_id: Optional[str] = None) -> DeliberationSession:
        """骨架起草失败后重试：不清空已锁定的 Step 1 维度，也不要求用户重新锁定。"""
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        try:
            with self._lock:
                session = self.get_session(project_id)
                if session.boundary is None:
                    raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
                if not session.pillar_states or not all(ps.locked for ps in session.pillar_states):
                    raise DeliberationError("ERR_STEP1_NOT_LOCKED", "尚未锁定全部维度，无法重新起草骨架。")
                if session.step2.current_skeleton is not None:
                    raise DeliberationError(
                        "ERR_STEP2_ALREADY_DRAFTED",
                        "当前已有骨架草案；如需重跑单个评审员请使用评审重试，不会覆盖已有草案与评议。",
                    )
                safe_emit(
                    emit,
                    "lead_designer",
                    "",
                    kind="typing",
                    step="step2",
                    text="正在重新起草完整方案大纲 v0…",
                )
            # 锁外执行起草 + 圆桌（_enter_step2_pipeline 内部自行做 CAS 与落盘）
            return self._enter_step2_pipeline(session, emit=emit)
        finally:
            safe_emit(emit, "lead_designer", "", kind="done", step="step2", text="")

    def step2_retry_reviewer(
        self,
        project_id: str,
        *,
        reviewer_role: str,
        stream_id: Optional[str] = None,
    ) -> DeliberationSession:
        """单独重试某一位未完成评审员；不重跑已成功的评审与主策起草。"""
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        try:
            with self._lock:
                session = self.get_session(project_id)
                if session.boundary is None:
                    raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
                if session.step2.current_skeleton is None:
                    msg = session.step2.last_error or "尚未起草骨架 v0，请先重试起草。"
                    raise DeliberationError("ERR_STEP2_NO_SKELETON", msg)
                if session.step2.frozen_skeleton is not None:
                    raise DeliberationError("ERR_STEP2_ALREADY_FROZEN", "骨架已冻结，不能再重跑评审。")
                role = str(reviewer_role or "").strip()
                if role not in REVIEWER_ROLES:
                    raise DeliberationError(
                        "ERR_STEP2_INVALID_REVIEWER",
                        f"未知评审员角色 '{role}'；可选值：{', '.join(REVIEWER_ROLES)}。",
                    )
                done_roles = {s.reviewer_role for s in session.step2.submissions}
                if role in done_roles:
                    raise DeliberationError("ERR_STEP2_REVIEWER_ALREADY_DONE", f"评审员 {role} 本轮已完成，无需重试。")
                base_token = self._session_token(session)
                step2_copy = session.step2.model_copy(deep=True)
                step2_copy.last_error = ""
                boundary_copy = session.boundary.model_copy(deep=True)
            # 锁外执行单个评审员模型调用（必要时含冲突分拣）
            ok, err = retry_reviewer_review(
                step2_copy,
                boundary_copy,
                self.registry,
                role,  # type: ignore[arg-type]
                emit=emit,
            )
            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                session.step2 = step2_copy
                session.stage = DeliberationStage.STEP2_SKELETON_REVIEW
                if ok:
                    self._append_event(
                        session,
                        "STEP2_REVIEWER_RETRIED",
                        payload={
                            "reviewer_role": role,
                            "succeeded_reviewers": [s.reviewer_role for s in session.step2.submissions],
                            "proposal_count": sum(
                                len(s.proposals) for s in session.step2.submissions if s.reviewer_role == role
                            ),
                        },
                    )
                    if not session.step2.failed_reviewers and len(session.step2.submissions) == len(REVIEWER_ROLES):
                        self._append_event(
                            session,
                            "STEP2_TRIAGE_READY",
                            payload={
                                "pile_a_count": len(session.step2.pile_a_proposals),
                                "pile_b_count": len(session.step2.pile_b_conflicts),
                            },
                        )
                else:
                    session.step2.last_error = err or "评审重试失败"
                    self._append_event(
                        session,
                        "STEP2_REVIEW_RETRY_FAILED",
                        payload={"reviewer_role": role, "error": session.step2.last_error},
                    )
                self._save_session(session)
                return session
        finally:
            safe_emit(emit, "lead_designer", "", kind="done", step="step2", text="")

    # ------------------------------------------------------------------
    # Step 2 · 堆 A 单步批复 / 堆 B 专场与人类 A/B 裁决 / 2E 合稿验 Diff
    # ------------------------------------------------------------------
    def step2_set_pitch_alignment(
        self,
        project_id: str,
        *,
        action: str = "confirm",
        feedback: str = "",
    ) -> DeliberationSession:
        """人类导演核对「游戏速览」短简介：确认理解一致，或补充哪里和预想不同。"""
        with self._lock:
            session = self.get_session(project_id)
            if session.step2.current_skeleton is None and session.step2.frozen_skeleton is None:
                raise DeliberationError("ERR_STEP2_NO_SKELETON", "方案大纲尚未起草，暂时无法核对游戏速览。")
            act = str(action or "confirm").strip().lower()
            note = str(feedback or "").strip()
            if len(note) > 600:
                raise DeliberationError(
                    "ERR_ALIGNMENT_FEEDBACK_TOO_LONG",
                    "补充说明请控制在 600 字以内，方便主策划准确理解。",
                )
            if act == "confirm":
                session.pitch_alignment = PitchAlignment(
                    status="CONFIRMED",
                    feedback=note,
                    updated_at=utc_now_iso(),
                )
            elif act == "feedback":
                if not note:
                    raise DeliberationError("ERR_ALIGNMENT_FEEDBACK_EMPTY", "请先写下哪里和你想的不一样。")
                if session.step2.frozen_skeleton is not None:
                    raise DeliberationError(
                        "ERR_ALIGNMENT_LOCKED",
                        "方案已锁定，无法再按补充重写大纲；如需调整，请在定稿页使用「局部修改出新版」。",
                    )
                session.pitch_alignment = PitchAlignment(
                    status="NEEDS_ADJUSTMENT",
                    feedback=note,
                    updated_at=utc_now_iso(),
                )
            elif act == "reset":
                session.pitch_alignment = PitchAlignment(status="PENDING", feedback="", updated_at=utc_now_iso())
            else:
                raise DeliberationError(
                    "ERR_ALIGNMENT_ACTION_INVALID",
                    "未知的对齐操作，仅支持 confirm / feedback / reset。",
                )
            self._append_event(
                session,
                "STEP2_PITCH_ALIGNMENT_UPDATED",
                payload=session.pitch_alignment.model_dump(mode="json"),
            )
            self._save_session(session)
            return session

    # ------------------------------------------------------------------
    # 人类发言区：随时写下的想法 / 修改意见（少量 OPEN 发言注入下一次生成）
    # ------------------------------------------------------------------
    def _open_human_note_texts(self, session: DeliberationSession) -> List[str]:
        notes = [n for n in (session.human_notes or []) if n.status == "OPEN" and str(n.text or "").strip()]
        return [f"[{n.note_id}][{n.target}] {short_text(str(n.text).strip(), 420)}" for n in notes[:12]]

    def _mark_human_notes_applied(self, session: DeliberationSession, label: str) -> None:
        now = utc_now_iso()
        for n in session.human_notes or []:
            if n.status == "OPEN":
                n.status = "APPLIED"
                n.applied_in = label
                n.applied_at = now

    def add_human_note(
        self,
        project_id: str,
        *,
        text: str,
        target: str = "general",
    ) -> DeliberationSession:
        clean = str(text or "").strip()
        if not clean:
            raise DeliberationError("ERR_HUMAN_NOTE_EMPTY", "请先写下你的想法或修改意见。")
        clean = clean[:2000]
        target_clean = str(target or "general").strip()[:40] or "general"
        with self._lock:
            session = self.get_session(project_id)
            used = {n.note_id for n in session.human_notes}
            seq = len(session.human_notes) + 1
            while f"NOTE-{seq:03d}" in used:
                seq += 1
            note = HumanNote(
                note_id=f"NOTE-{seq:03d}",
                text=clean,
                target=target_clean,
                stage=str(session.stage.value if hasattr(session.stage, "value") else session.stage),
                status="OPEN",
                created_at=utc_now_iso(),
            )
            session.human_notes.append(note)
            # Step 1 融合区里人类改写想法：作废旧融合预览，强制按最新发言重新融合（让发言真正改到定调）
            if target_clean in ("step1_fusion", "general") and session.stage in (
                DeliberationStage.STEP1_CARD_PICK,
                DeliberationStage.STEP1_FUSION_CONFIRM,
            ):
                cur = self._active_pillar_state(session)
                if cur is not None and (cur.fusion_check is not None or session.tray_fusion_check is not None):
                    cur.fusion_check = None
                    session.tray_fusion_check = None
                    if session.stage == DeliberationStage.STEP1_FUSION_CONFIRM:
                        session.stage = DeliberationStage.STEP1_CARD_PICK
            self._append_event(
                session,
                "HUMAN_NOTE_ADDED",
                payload={"note_id": note.note_id, "target": note.target, "stage": note.stage},
            )
            self._save_session(session)
            return session

    def delete_human_note(self, project_id: str, note_id: str) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            before = len(session.human_notes)
            session.human_notes = [n for n in session.human_notes if n.note_id != note_id]
            if len(session.human_notes) == before:
                raise DeliberationError("ERR_HUMAN_NOTE_NOT_FOUND", "没有找到这条发言，可能已经被删除了。")
            self._append_event(session, "HUMAN_NOTE_DELETED", payload={"note_id": note_id})
            self._save_session(session)
            return session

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
            self._append_event(
                session,
                "STEP2_PILE_A_DECIDED",
                payload=dec.model_dump(mode="json"),
            )
            self._save_session(session)
            return session

    def step2_resolve_pile_b(
        self,
        project_id: str,
        *,
        conflict_id: str,
        preferred_exit: str = "COMPROMISE_THIRD_WAY",
        human_choice: Optional[str] = None,
        direct_side: Optional[str] = None,
        custom_decision: Optional[str] = None,
        stream_id: Optional[str] = None,
    ) -> DeliberationSession:
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        try:
            with self._lock:
                session = self.get_session(project_id)
                if session.boundary is None:
                    raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
                base_token = self._session_token(session)
                step2_copy = session.step2.model_copy(deep=True)
                adr_copy = [a.model_copy(deep=True) for a in session.adr_entries]
                boundary_copy = session.boundary.model_copy(deep=True)
            # 锁外执行堆 B 协调模型调用
            conf = resolve_pile_b_conflict(
                step2_copy,
                adr_copy,
                boundary_copy,
                self.registry,
                conflict_id=conflict_id,
                preferred_exit=preferred_exit,
                human_choice=human_choice,
                direct_side=direct_side,
                custom_decision=custom_decision,
                emit=emit,
            )
            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                session.step2 = step2_copy
                session.adr_entries = adr_copy
                if conf.status == "AWAITING_HUMAN_AB":
                    session.stage = DeliberationStage.STEP2_HUMAN_CHOICE
                else:
                    any_wait = any(c.status == "AWAITING_HUMAN_AB" for c in session.step2.pile_b_conflicts)
                    session.stage = (
                        DeliberationStage.STEP2_HUMAN_CHOICE if any_wait else DeliberationStage.STEP2_SKELETON_REVIEW
                    )
                self._append_event(
                    session,
                    "STEP2_PILE_B_UPDATED",
                    payload={"conflict_id": conf.conflict_id, "status": conf.status, "exit_type": conf.exit_type, "adr_ref": conf.adr_ref},
                )
                self._save_session(session)
                return session
        finally:
            safe_emit(emit, "lead_designer", "", kind="done", step="step2", text="")

    def _add_failover_observer(self, observer: Callable[[Dict[str, Any]], None]) -> None:
        with self._failover_observers_lock:
            if observer not in self._active_failover_observers:
                self._active_failover_observers.append(observer)

    def _remove_failover_observer(self, observer: Callable[[Dict[str, Any]], None]) -> None:
        with self._failover_observers_lock:
            self._active_failover_observers = [fn for fn in self._active_failover_observers if fn is not observer]

    def _on_registry_failover(self, event: Dict[str, Any]) -> None:
        with self._failover_observers_lock:
            observers = list(self._active_failover_observers)
        for fn in observers:
            try:
                fn(dict(event))
            except Exception:
                pass

    def _handle_runtime_model_failover(
        self,
        *,
        agent_key: str,
        failed_provider: str,
        failed_model: str,
        error_message: str,
        tried: set[Tuple[str, str]],
    ) -> Any:
        """运行期自动切模处理器：锁内去重 + 先探活后切换，避免并发线程重复探活/切模。"""
        if self.registry.force_mock:
            return None
        with self._failover_lock:
            # 并发去重：若另一工作线程已将该槽位切离 failed_model，直接复用新适配器，不重复探活
            cur_adp: Any = None
            if agent_key.startswith("card_pool:"):
                try:
                    idx = int(agent_key.split(":", 1)[1])
                    if 0 <= idx < len(self.registry._card_pool):
                        cur_adp = self.registry._card_pool[idx]
                except ValueError:
                    cur_adp = None
            else:
                cur_adp = self.registry._adapters.get(agent_key)
            if cur_adp is not None:
                cur_mode = str(getattr(cur_adp, "mode", "mock") or "mock")
                cur_model = str(getattr(cur_adp, "model", "") or "")
                cur_pair = (str(getattr(cur_adp, "provider", "") or ""), cur_model)
                if cur_mode != "mock" and cur_model != failed_model and cur_pair not in tried:
                    return cur_adp

            # note: model_pool deliberation rows use raw agent_key as `key` (not `delib::...`)
            result = self.model_pool.failover_failed_model(
                failed_model=failed_model,
                role_key=agent_key,
                error_message=error_message,
                verify_probe=True,
                max_probe_tries=4,
            )
            new_spec: Optional[Dict[str, Any]] = None
            if isinstance(result.get("replacement"), dict):
                new_spec = dict(result["replacement"])
            elif result.get("switched"):
                new_model_id = str(result.get("new_model_id") or "").strip()
                src = None
                if new_model_id:
                    src = next((m for m in self.model_pool.models if m.get("id") == new_model_id), None)
                if src is not None:
                    new_spec = {
                        "adapter": src.get("adapter"),
                        "provider": src.get("provider"),
                        "runtime": src.get("runtime"),
                        "model": src.get("model"),
                        "api_base": src.get("api_base", ""),
                        "api_key_env": src.get("api_key_env", ""),
                        "api_key": src.get("api_key", ""),
                    }
                else:
                    expanded = self.model_pool.expand_deliberation_agents()
                    hit = next((x for x in expanded if x.get("key") == agent_key), None)
                    if hit is not None:
                        new_spec = dict(hit)
            if not new_spec:
                return None
            new_adapter = str(new_spec.get("adapter") or "mock").strip().lower()
            new_model = str(new_spec.get("model") or "").strip()
            new_provider = str(new_spec.get("provider") or "").strip()
            if new_adapter == "mock" or not new_model:
                return None
            if (new_provider, new_model) in tried:
                return None
            return self.registry.replace_agent_spec(agent_key, new_spec)

    def step2_merge_and_verify(self, project_id: str, *, stream_id: Optional[str] = None) -> DeliberationSession:
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)

        def _on_failover(ev: Dict[str, Any]) -> None:
            safe_emit(
                emit,
                str(ev.get("agent_key") or "lead_designer"),
                str(ev.get("to_model") or ""),
                kind="message",
                step="step2",
                text=f"模型 {ev.get('from_model', '')} 调用失败，已自动探活切换至 {ev.get('to_model', '')} 并重试",
                tag="自动切模",
            )

        self._add_failover_observer(_on_failover)
        try:
            with self._lock:
                session = self.get_session(project_id)
                max_rev = int(self.config.get("policy", {}).get("max_skeleton_revisions", 2))
                base_token = self._session_token(session)
                step2_snapshot = session.step2.model_copy(deep=True)
                adr_snapshot = [a.model_copy(deep=True) for a in session.adr_entries]
                boundary_snapshot = session.boundary.model_copy(deep=True) if session.boundary else None
                old_align = session.pitch_alignment.model_copy(deep=True)
                old_pitch = (
                    str(session.step2.current_skeleton.root.ten_sec_store_pitch or "")
                    if session.step2.current_skeleton is not None
                    else ""
                )
                alignment_feedback = old_align.feedback if old_align.status == "NEEDS_ADJUSTMENT" else ""
                human_directives = self._open_human_note_texts(session)
            # 锁外执行合稿 + 四方复核模型调用（传入副本，失败时不污染磁盘状态）
            try:
                diff_rev, frozen = merge_and_verify_skeleton(
                    step2_snapshot,
                    adr_snapshot,
                    self.registry,
                    max_revisions=max_rev,
                    emit=emit,
                    boundary=boundary_snapshot,
                    alignment_feedback=alignment_feedback,
                    human_directives=human_directives,
                )
            except Exception as exc:
                code = str(getattr(exc, "code", "ERR_STEP2_MERGE_FAILED") or "ERR_STEP2_MERGE_FAILED")
                msg = str(getattr(exc, "message", "") or exc)
                with self._lock:
                    session = self.get_session(project_id)
                    self._require_unchanged(session, base_token, project_id)
                    session.step2.last_error = f"[{code}] {msg}"
                    self._append_event(
                        session,
                        "STEP2_MERGE_FAILED",
                        payload={"error_code": code, "message": msg},
                    )
                    safe_emit(
                        emit,
                        "lead_designer",
                        "",
                        kind="message",
                        step="step2",
                        text=f"合稿复核失败：{msg}",
                        tag="流程中断",
                    )
                    self._save_session(session)
                raise
            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                session.step2 = step2_snapshot
                session.adr_entries = adr_snapshot
                self._mark_human_notes_applied(session, "方案合稿")
                new_pitch = (
                    str(session.step2.current_skeleton.root.ten_sec_store_pitch or "")
                    if session.step2.current_skeleton is not None
                    else ""
                )
                if old_align.status == "NEEDS_ADJUSTMENT" or (
                    old_align.status == "CONFIRMED" and new_pitch != old_pitch
                ):
                    session.pitch_alignment = PitchAlignment(
                        status="PENDING",
                        feedback="",
                        updated_at=utc_now_iso(),
                    )
                    self._append_event(
                        session,
                        "STEP2_PITCH_ALIGNMENT_UPDATED",
                        payload=session.pitch_alignment.model_dump(mode="json"),
                    )
                if frozen:
                    session.stage = DeliberationStage.STEP2_FROZEN
                else:
                    any_ab = any(c.status == "AWAITING_HUMAN_AB" for c in session.step2.pile_b_conflicts)
                    session.stage = (
                        DeliberationStage.STEP2_HUMAN_CHOICE if any_ab else DeliberationStage.STEP2_SKELETON_REVIEW
                    )
                self._append_event(
                    session,
                    "STEP2_DIFF_VERIFIED",
                    payload={"to_version": diff_rev.to_version, "frozen": frozen, "verdicts": diff_rev.reviewer_verdicts},
                )
                self._save_session(session)
                return session
        finally:
            self._remove_failover_observer(_on_failover)
            safe_emit(emit, "lead_designer", "", kind="done", step="step2", text="")

    # ------------------------------------------------------------------
    # Step 3 · 沿同一棵树单遍填充（3A + 3B 两拍 + 3C Reduce + 3D 整表复述）
    # ------------------------------------------------------------------
    @staticmethod
    def _apply_target_dev_hours_to_step3(session: DeliberationSession) -> None:
        """若项目设定了规定开发工期，将其幂等地写入 MASTER_GDD、gdd_index 与 system_requirements 元数据，不破坏严格 manifest schema。"""
        if session.boundary is None or session.boundary.target_dev_hours is None:
            return
        hours = float(session.boundary.target_dev_hours)
        hours_label = f"{hours:g}"

        md = session.step3.reduced_master_gdd_md or ""
        if md and "**规定工期**：" not in md:
            lines = md.splitlines()
            inserted = False
            for idx, ln in enumerate(lines[:10]):
                if ln.startswith("> **体量档位**："):
                    lines[idx] = f"{ln} · **规定工期**：`{hours_label} 小时`"
                    inserted = True
                    break
            if not inserted:
                insert_at = 1 if lines and lines[0].startswith("# ") else 0
                lines.insert(insert_at, f"> **规定工期**：`{hours_label} 小时`")
            session.step3.reduced_master_gdd_md = "\n".join(lines).rstrip() + "\n"

        if isinstance(session.step3.reduced_gdd_index, dict) and session.step3.reduced_gdd_index:
            pacing = session.step3.reduced_gdd_index.get("pacing_summary")
            if not isinstance(pacing, dict):
                pacing = {}
                session.step3.reduced_gdd_index["pacing_summary"] = pacing
            pacing["target_dev_hours"] = hours

        sys_tbl = session.step3.reduced_requirements.get("system")
        if isinstance(sys_tbl, dict):
            gc = sys_tbl.get("global_constraints")
            if not isinstance(gc, dict):
                gc = {}
                sys_tbl["global_constraints"] = gc
            gc["target_dev_hours"] = hours

    @staticmethod
    def _sanitize_step3_progress(raw: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: v for k, v in raw.items() if k != "started_mono"}
        out["active_workers"] = list(raw.get("active_workers") or [])
        out["failovers"] = [dict(x) for x in (raw.get("failovers") or [])]
        if raw.get("status") == "running" and raw.get("started_mono") is not None:
            out["elapsed_sec"] = round(max(0.0, time.monotonic() - float(raw["started_mono"])), 1)
        return out

    @staticmethod
    def _build_default_step3_progress(session: Optional[DeliberationSession], project_id: str) -> Dict[str, Any]:
        skel = session.step2.frozen_skeleton if session is not None else None
        systems_total = len(skel.systems) if skel is not None else 0
        scenes_total = sum(len(r.leaves) for r in skel.world_regions) if skel is not None else 0
        echoes_total = 4
        if session is not None and session.step3.system_fills:
            sys_done = len(session.step3.system_fills)
            scn_done = len(session.step3.world_fills)
            sys_tot = max(systems_total, sys_done)
            scn_tot = max(scenes_total, scn_done)
            total_units = sys_tot + scn_tot + 2 + echoes_total
            return {
                "project_id": project_id,
                "status": "done",
                "phase": "done",
                "phase_label": "全部完成",
                "systems_done": sys_done,
                "systems_total": sys_tot,
                "scenes_done": scn_done,
                "scenes_total": scn_tot,
                "matrix_done": True,
                "copywriting_done": True,
                "echoes_done": len(session.step3.understanding_echoes),
                "echoes_total": echoes_total,
                "completed_units": total_units,
                "total_units": total_units,
                "percent": 100,
                "current_label": "详细设计已全部生成",
                "active_workers": [],
                "elapsed_sec": 0.0,
                "started_at": "",
                "failovers": [],
                "error": "",
                "error_code": "",
            }
        total_units = systems_total + scenes_total + 2 + echoes_total
        return {
            "project_id": project_id,
            "status": "idle",
            "phase": "idle",
            "phase_label": "等待生成",
            "systems_done": 0,
            "systems_total": systems_total,
            "scenes_done": 0,
            "scenes_total": scenes_total,
            "matrix_done": False,
            "copywriting_done": False,
            "echoes_done": 0,
            "echoes_total": echoes_total,
            "completed_units": 0,
            "total_units": total_units,
            "percent": 0,
            "current_label": "",
            "active_workers": [],
            "elapsed_sec": 0.0,
            "started_at": "",
            "failovers": [],
            "error": "",
            "error_code": "",
        }

    def get_step3_progress(self, project_id: str) -> Dict[str, Any]:
        with self._step3_progress_lock:
            cur = self._step3_progress.get(project_id)
            if cur is not None:
                return self._sanitize_step3_progress(cur)
        session = self.get_session(project_id)
        return self._build_default_step3_progress(session, project_id)

    def _init_step3_progress_locked(
        self,
        project_id: str,
        *,
        systems_total: int,
        scenes_total: int,
        preserve_if_running: bool = False,
    ) -> Dict[str, Any]:
        existing = self._step3_progress.get(project_id)
        if preserve_if_running and existing is not None and existing.get("status") == "running":
            return existing
        now_iso = utc_now_iso()
        now_mono = time.monotonic()
        total_units = systems_total + scenes_total + 2 + 4
        state: Dict[str, Any] = {
            "project_id": project_id,
            "status": "running",
            "phase": "init",
            "phase_label": "正在准备并行撰写",
            "systems_done": 0,
            "systems_total": systems_total,
            "scenes_done": 0,
            "scenes_total": scenes_total,
            "matrix_done": False,
            "copywriting_done": False,
            "echoes_done": 0,
            "echoes_total": 4,
            "completed_units": 0,
            "total_units": total_units,
            "percent": 0,
            "current_label": "正在召集各工种专家并行展开…",
            "active_workers": [],
            "elapsed_sec": 0.0,
            "started_at": now_iso,
            "started_mono": now_mono,
            "failovers": [],
            "error": "",
            "error_code": "",
        }
        self._step3_progress[project_id] = state
        return state

    def start_step3_tree_fill_async(
        self,
        project_id: str,
        *,
        stream_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None or session.step2.frozen_skeleton is None:
                raise DeliberationError("ERR_STEP3_SKELETON_NOT_FROZEN", "骨架尚未在 Step 2E 冻结，无法执行 Step 3 填肉。")
            skel = session.step2.frozen_skeleton
            systems_total = len(skel.systems)
            scenes_total = sum(len(r.leaves) for r in skel.world_regions)

        with self._step3_progress_lock:
            t = self._step3_threads.get(project_id)
            cur = self._step3_progress.get(project_id)
            if t is not None and t.is_alive() and cur is not None and cur.get("status") == "running":
                return self._sanitize_step3_progress(cur)
            init_state = self._init_step3_progress_locked(
                project_id,
                systems_total=systems_total,
                scenes_total=scenes_total,
                preserve_if_running=False,
            )
            snapshot = self._sanitize_step3_progress(init_state)

            def _worker() -> None:
                try:
                    self.step3_run_tree_fill(project_id, stream_id=stream_id)
                except Exception:
                    pass
                finally:
                    with self._step3_progress_lock:
                        if self._step3_threads.get(project_id) is threading.current_thread():
                            self._step3_threads.pop(project_id, None)

            thread = threading.Thread(
                target=_worker,
                name=f"step3-fill-{project_id[:16]}",
                daemon=True,
            )
            self._step3_threads[project_id] = thread
            thread.start()
            return snapshot

    def step3_run_tree_fill(self, project_id: str, *, stream_id: Optional[str] = None) -> DeliberationSession:
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)

        def _on_failover(ev: Dict[str, Any]) -> None:
            record = {
                "agent_key": str(ev.get("agent_key") or ""),
                "from_model": str(ev.get("from_model") or ""),
                "to_model": str(ev.get("to_model") or ""),
                "reason": str(ev.get("reason") or "")[:240],
                "at": str(ev.get("at") or utc_now_iso()),
            }
            with self._step3_progress_lock:
                prog = self._step3_progress.get(project_id)
                if prog is not None and prog.get("status") == "running":
                    fos = list(prog.get("failovers") or [])
                    fos.append(record)
                    prog["failovers"] = fos[-30:]
                    prog["current_label"] = f"模型 {record['from_model']} 调用失败，已自动切换至 {record['to_model']}"
            safe_emit(
                emit,
                record["agent_key"] or "lead_designer",
                record["to_model"],
                kind="message",
                step="step3",
                text=f"模型 {record['from_model']} 调用失败，已自动探活切换至 {record['to_model']} 并重试",
                tag="自动切模",
            )

        def _on_progress(snap: Dict[str, Any]) -> None:
            if not isinstance(snap, dict):
                return
            with self._step3_progress_lock:
                cur = self._step3_progress.get(project_id)
                if cur is None:
                    return
                started_at = cur.get("started_at", "")
                started_mono = cur.get("started_mono")
                failovers = list(cur.get("failovers") or [])
                for k in (
                    "phase",
                    "phase_label",
                    "systems_done",
                    "systems_total",
                    "scenes_done",
                    "scenes_total",
                    "matrix_done",
                    "copywriting_done",
                    "echoes_done",
                    "echoes_total",
                    "completed_units",
                    "total_units",
                    "percent",
                    "current_label",
                    "active_workers",
                ):
                    if k in snap:
                        cur[k] = list(snap[k]) if k == "active_workers" and isinstance(snap[k], list) else snap[k]
                cur["project_id"] = project_id
                cur["status"] = "running"
                cur["started_at"] = started_at
                cur["started_mono"] = started_mono
                cur["failovers"] = failovers
                if started_mono is not None:
                    cur["elapsed_sec"] = round(max(0.0, time.monotonic() - float(started_mono)), 1)

        progress_initialized = False
        self._add_failover_observer(_on_failover)
        try:
            with self._lock:
                session = self.get_session(project_id)
                if session.boundary is None or session.step2.frozen_skeleton is None:
                    raise DeliberationError("ERR_STEP3_SKELETON_NOT_FROZEN", "骨架尚未在 Step 2E 冻结，无法执行 Step 3 填肉。")
                base_token = self._session_token(session)
                boundary_copy = session.boundary.model_copy(deep=True)
                skeleton_copy = session.step2.frozen_skeleton.model_copy(deep=True)
                canon_copy = [c.model_copy(deep=True) for c in session.canon_entries]
                human_directives = self._open_human_note_texts(session)
            systems_total = len(skeleton_copy.systems)
            scenes_total = sum(len(r.leaves) for r in skeleton_copy.world_regions)
            with self._step3_progress_lock:
                self._init_step3_progress_locked(
                    project_id,
                    systems_total=systems_total,
                    scenes_total=scenes_total,
                    preserve_if_running=True,
                )
                progress_initialized = True

            # 锁外执行 Step 3 全部 LLM 填充（历史最长 500s+）
            fill_kwargs: Dict[str, Any] = {
                "human_directives": human_directives,
                "emit": emit,
            }
            if "on_progress" in inspect.signature(run_step3_tree_fill).parameters:
                fill_kwargs["on_progress"] = _on_progress
            new_step3 = run_step3_tree_fill(
                boundary_copy,
                skeleton_copy,
                canon_copy,
                self.registry,
                **fill_kwargs,
            )
            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                session.step3 = new_step3
                self._apply_target_dev_hours_to_step3(session)
                self._mark_human_notes_applied(session, "展开详细设计")
                session.stage = DeliberationStage.STEP3_FILLED
                self._append_event(
                    session,
                    "STEP3_TREE_FILLED",
                    payload={
                        "systems": len(session.step3.system_fills),
                        "world_scenes": len(session.step3.world_fills),
                        "echoes": sorted(session.step3.understanding_echoes.keys()),
                    },
                )
                self._save_session(session)
            with self._step3_progress_lock:
                prog = self._step3_progress.get(project_id)
                if prog is not None:
                    sys_done = len(session.step3.system_fills)
                    scn_done = len(session.step3.world_fills)
                    total_units = max(sys_done, systems_total) + max(scn_done, scenes_total) + 2 + 4
                    started_mono = prog.get("started_mono")
                    prog.update(
                        {
                            "status": "done",
                            "phase": "done",
                            "phase_label": "全部完成",
                            "systems_done": sys_done,
                            "systems_total": max(sys_done, systems_total),
                            "scenes_done": scn_done,
                            "scenes_total": max(scn_done, scenes_total),
                            "matrix_done": True,
                            "copywriting_done": True,
                            "echoes_done": len(session.step3.understanding_echoes),
                            "echoes_total": 4,
                            "completed_units": total_units,
                            "total_units": total_units,
                            "percent": 100,
                            "current_label": "详细设计已全部生成",
                            "active_workers": [],
                            "error": "",
                            "error_code": "",
                            "elapsed_sec": round(max(0.0, time.monotonic() - float(started_mono)), 1)
                            if started_mono is not None
                            else float(prog.get("elapsed_sec") or 0.0),
                        }
                    )
            return session
        except Exception as exc:
            if progress_initialized:
                err_msg = str(getattr(exc, "message", "") or exc)
                err_code = str(getattr(exc, "code", "ERR_STEP3_FAILED") or "ERR_STEP3_FAILED")
                with self._step3_progress_lock:
                    prog = self._step3_progress.get(project_id)
                    if prog is not None:
                        started_mono = prog.get("started_mono")
                        prog.update(
                            {
                                "status": "error",
                                "phase": "error",
                                "phase_label": "生成中断",
                                "active_workers": [],
                                "current_label": err_msg[:120],
                                "error": err_msg,
                                "error_code": err_code,
                                "elapsed_sec": round(max(0.0, time.monotonic() - float(started_mono)), 1)
                                if started_mono is not None
                                else float(prog.get("elapsed_sec") or 0.0),
                            }
                        )
            raise
        finally:
            self._remove_failover_observer(_on_failover)
            safe_emit(emit, "lead_designer", "", kind="done", step="step3", text="")

    # ------------------------------------------------------------------
    # Step 4 · 写后硬规则审计 + 单节点定向补丁（2 轮熔断上限）
    # ------------------------------------------------------------------
    def step4_run_audit(
        self,
        project_id: str,
        *,
        stream_id: Optional[str] = None,
    ) -> Tuple[DeliberationSession, Step4AuditReport]:
        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        try:
            with self._lock:
                session = self.get_session(project_id)
                if session.boundary is None or session.step2.frozen_skeleton is None:
                    raise DeliberationError("ERR_STEP4_NOT_READY", "尚未完成 Step 3 填肉归并。")
                policy = self.config.get("policy", {})
                round_idx = len(session.step4_reports) + 1
                base_token = self._session_token(session)
                boundary_copy = session.boundary.model_copy(deep=True)
                skeleton_copy = session.step2.frozen_skeleton.model_copy(deep=True)
                step3_copy = session.step3.model_copy(deep=True)
                canon_copy = [c.model_copy(deep=True) for c in session.canon_entries]
                backlog_copy = [b.model_copy(deep=True) for b in session.backlog_ideas]
            # 锁外执行 4A 机械检查 + 4B 体检模型调用
            report = run_step4_audit(
                boundary_copy,
                skeleton_copy,
                step3_copy,
                canon_copy,
                backlog_copy,
                self.registry,
                round_index=round_idx,
                max_first_5min_concepts=int(policy.get("max_first_5min_concepts", 3)),
                max_anchor_systems=int(policy.get("max_anchor_systems", 2)),
                max_patch_rounds=int(policy.get("max_step4_patch_rounds", 2)),
                emit=emit,
            )
            with self._lock:
                session = self.get_session(project_id)
                self._require_unchanged(session, base_token, project_id)
                # run_step4_audit 可能把 GOLDEN_SPARK 旁路写入 backlog_ideas，需合并回会话
                session.backlog_ideas = backlog_copy
                session.step4_reports.append(report)
                if report.passed or report.fuse_tripped_for_human:
                    session.stage = DeliberationStage.STEP5_AWAITING_SIGNOFF
                else:
                    session.stage = DeliberationStage.STEP4_AUDITED
                self._append_event(
                    session,
                    "STEP4_AUDITED",
                    payload={"round": round_idx, "passed": report.passed, "fuse_tripped": report.fuse_tripped_for_human, "issues": len(report.issues)},
                )
                self._save_session(session)
                return session, report
        finally:
            safe_emit(emit, "post_write_auditor", "", kind="done", step="step4", text="")

    def step4_patch_node(
        self,
        project_id: str,
        *,
        tree_path: str,
        field_updates: Dict[str, Any],
    ) -> Tuple[DeliberationSession, Step4AuditReport]:
        """仅对真缺口单个树节点打定向补丁 → 重跑 $0 Tree Reduce + 复述 + Step 4 审计（受 2 轮熔断保护）。"""
        if not isinstance(field_updates, dict):
            raise DeliberationError("ERR_STEP4_INVALID_PATCH", "field_updates 必须是对象。")

        def _node_error(field_name: str, exc: ValidationError) -> DeliberationError:
            return DeliberationError(
                "ERR_STEP4_INVALID_PATCH",
                f"补丁字段 '{field_name}' 类型或枚举值不合法，已拒绝写入。",
                {
                    "tree_path": tree_path,
                    "field": field_name,
                    "errors": [
                        {
                            "loc": [str(x) for x in e.get("loc", ())],
                            "msg": str(e.get("msg", "")),
                            "type": str(e.get("type", "")),
                        }
                        for e in exc.errors(include_url=False)
                    ],
                },
            )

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

            # SUP-10：在深拷贝候选上应用补丁并逐节点做 pydantic 校验，非法值绝不落盘
            candidate = session.model_copy(deep=True)
            sys_keys = [
                key
                for key, sf in candidate.step3.system_fills.items()
                if sf.tree_path == tree_path or sf.sys_id == tree_path
            ]
            world_keys = [
                key
                for key, wf in candidate.step3.world_fills.items()
                if wf.tree_path == tree_path or wf.scene_id == tree_path
            ]
            if not sys_keys and not world_keys:
                raise DeliberationError("ERR_STEP4_NODE_NOT_FOUND", f"未定位到树节点 '{tree_path}'。")

            for key in sys_keys:
                sf = candidate.step3.system_fills[key]
                data = sf.model_dump(mode="json")
                for field_name, value in field_updates.items():
                    if field_name in SystemNodeFill.model_fields:
                        data[field_name] = value
                    elif field_name in DeliverableDraft.model_fields:
                        data["system_deliverable"][field_name] = value
                    else:
                        raise DeliberationError(
                            "ERR_STEP4_INVALID_PATCH",
                            f"不支持的补丁字段 '{field_name}'。",
                            {"tree_path": tree_path, "field": field_name},
                        )
                try:
                    candidate.step3.system_fills[key] = SystemNodeFill.model_validate(data)
                except ValidationError as exc:
                    raise _node_error(",".join(str(k) for k in field_updates.keys()), exc) from exc

            for key in world_keys:
                wf = candidate.step3.world_fills[key]
                data = wf.model_dump(mode="json")
                for field_name, value in field_updates.items():
                    if field_name in WorldSceneFill.model_fields:
                        data[field_name] = value
                    else:
                        raise DeliberationError(
                            "ERR_STEP4_INVALID_PATCH",
                            f"不支持的补丁字段 '{field_name}'。",
                            {"tree_path": tree_path, "field": field_name},
                        )
                try:
                    candidate.step3.world_fills[key] = WorldSceneFill.model_validate(data)
                except ValidationError as exc:
                    raise _node_error(",".join(str(k) for k in field_updates.keys()), exc) from exc

            candidate.step4_patch_rounds += 1
            # 保存前统一整会话校验，避免落盘后重载触发 ValidationError
            self._validate_session(
                candidate,
                error_code="ERR_STEP4_INVALID_PATCH",
                message="补丁后的会话未通过 schema 校验，已拒绝写入。",
            )
            base_token = self._session_token(session)

        # 锁外执行确定性 Tree Reduce 与整表复述模型调用
        tree_reduce(candidate.boundary, candidate.step2.frozen_skeleton, candidate.step3)
        generate_whole_table_echoes(
            candidate.boundary, candidate.step3, self.registry,
            skeleton=candidate.step2.frozen_skeleton,
        )
        for d, echo in candidate.step3.understanding_echoes.items():
            if d in candidate.step3.reduced_requirements:
                candidate.step3.reduced_requirements[d]["understanding_echo"] = echo.model_dump(mode="json")
        self._validate_session(candidate)

        with self._lock:
            fresh = self.get_session(project_id)
            self._require_unchanged(fresh, base_token, project_id)
            self._append_event(
                candidate,
                "STEP4_NODE_PATCHED",
                payload={"tree_path": tree_path, "patch_round": candidate.step4_patch_rounds},
            )
            self._save_session(candidate)

        return self.step4_run_audit(project_id)

    # 4A 机械类 issue：由占位词清洗/req_id 去重/Canon 模板对齐等机械手段处理，不走语义修复
    _STEP4_MECHANICAL_CODES = frozenset(
        {
            "DUPLICATE_REQ_ID",
            "CANON_RULE_MISMATCH",
            "CANON_CONTRADICTS_SEED",
            "UNDECLARED_STATE_REF",
            "UNDECLARED_EVENT_REF",
            "UNDECLARED_CANON_REF",
            "MISSING_UNDERSTANDING_ECHO",
        }
    )

    @classmethod
    def _step4_semantic_fixable(cls, issue: AuditIssue) -> bool:
        """语义类可修复 issue：非机械类且体检员给出了明确改写方向。"""
        return issue.code not in cls._STEP4_MECHANICAL_CODES and bool((issue.suggested_fix or "").strip())

    @staticmethod
    def _declare_missing_symbols(candidate, issues):
        import re

        systems = [sf.system_deliverable for sf in candidate.step3.system_fills.values()]
        if not systems:
            return 0
        count = 0
        for code, prefix, field in (
            ("UNDECLARED_STATE_REF", "ST_", "exposed_state_ids"),
            ("UNDECLARED_EVENT_REF", "EVT_", "emitted_event_ids"),
        ):
            declared = {x["id"] for sys in systems for x in getattr(sys, field)}
            for symbol in sorted({i.symbol for i in issues if i.code == code} - declared):
                if not re.fullmatch(prefix + r"[A-Z0-9][A-Za-z0-9_]*", symbol):
                    continue
                ref_field = "linked_state_ids" if prefix == "ST_" else "trigger_event_ids"
                refs = [item for disc in ("narrative", "art", "audio")
                        for item in candidate.step3.reduced_requirements.get(disc, {}).get("stage_deliverables", [])
                        if symbol in item.get(ref_field, [])]
                targets = {item.get("linked_gdd_ref") for item in refs}
                owner = next((s for s in systems if s.linked_gdd_ref in targets), systems[0])
                entry = {"id": symbol, "meaning": symbol[len(prefix):].replace("_", " ").lower()}
                if prefix == "ST_":
                    entry["value_type"] = "number"
                getattr(owner, field).append(entry)
                count += 1
        return count

    def step4_auto_fix(self, project_id: str, *, stream_id: Optional[str] = None) -> Tuple[DeliberationSession, Step4AuditReport]:
        """针对 Step 4 体检红灯问题执行一键自动修复并重检（机械清洗 + 语义修复；熔断后仍有可修复项时放宽至 max_rounds+3 硬顶）。"""
        from .step2_skeleton import clamp_pacing_budget
        from .step4_auditor import HOW_BLACKLIST_RE, PLACEHOLDER_RE

        emit, _ = self._make_live_emitter(project_id=project_id, stream_id=stream_id)
        safe_emit(emit, "lead_designer", "", kind="typing", step="step4", text="正在针对体检问题自动修补完善细节…")
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None or session.step2.frozen_skeleton is None:
                raise DeliberationError("ERR_STEP4_NOT_READY", "缺少冻结骨架，无法自动修复。")
            _last = session.step4_reports[-1] if session.step4_reports else None
            _fixable = bool(
                _last
                and any(
                    i.code in ("UNDECLARED_STATE_REF", "UNDECLARED_EVENT_REF", "DUPLICATE_REQ_ID", "CANON_RULE_MISMATCH", "CANON_CONTRADICTS_SEED")
                    or self._step4_semantic_fixable(i)
                    for i in _last.issues
                )
            )
            if session.step4_reports and (session.step4_reports[-1].passed or (session.step4_reports[-1].fuse_tripped_for_human and not _fixable)):
                session.stage = DeliberationStage.STEP5_AWAITING_SIGNOFF
                self._save_session(session)
                return session, session.step4_reports[-1]

            policy = self.config.get("policy", {})
            max_rounds = int(policy.get("max_step4_patch_rounds", 2))
            if session.step4_patch_rounds >= max_rounds:
                # 熔断放宽：仍有可修复 issue 时不直接交人，允许继续修补，硬顶 max_rounds+3 防死循环
                if not (_fixable and session.step4_patch_rounds < max_rounds + 3):
                    if session.step4_reports:
                        session.step4_reports[-1].fuse_tripped_for_human = True
                    session.stage = DeliberationStage.STEP5_AWAITING_SIGNOFF
                    self._save_session(session)
                    return session, session.step4_reports[-1]
            _semantic_issues = [i for i in _last.issues if self._step4_semantic_fixable(i)] if _last else []
            _prev_substantive_blocking = [
                i for i in (_last.issues if _last else [])
                if i.severity == "BLOCKING"
                and i.layer == "4B_EXPERIENCE"
                and not self._is_step4_echo_or_canon_issue(i)
            ]
            base_token = self._session_token(session)
            candidate = session.model_copy(deep=True)
            content_fingerprint_before = self._step4_source_content_fingerprint(candidate)

        def _clean_text(val: str) -> str:
            s = PLACEHOLDER_RE.sub("按当前体验方案执行", val or "")
            # 连同版本号和「引擎」后缀一起替换，避免留下「… 4 引擎」这类半截实现词
            s = re.sub(
                r"\b(?:Godot|Unity|Unreal|UE5)\b(?:\s*\d+(?:\.\d+)*)?\s*(?:引擎|engine)?",
                "通用表现层",
                s,
                flags=re.IGNORECASE,
            )
            s = HOW_BLACKLIST_RE.sub("通用表现层", s)
            return s.strip()

        def _clean_str_list(vals: Any) -> Tuple[List[str], bool]:
            src = [str(x or "") for x in (vals or [])]
            cleaned = [_clean_text(x) for x in src]
            return cleaned, cleaned != src

        def _clean_deliverable(item: Any) -> int:
            """清洗任一交付项里的玩家可见/规则文本；保留 ID、路径与符号引用不动。"""
            n = 0
            for field in ("title", "deliverable_spec"):
                raw_v = str(getattr(item, field, "") or "")
                cleaned_v = _clean_text(raw_v)
                if cleaned_v and cleaned_v != raw_v:
                    setattr(item, field, cleaned_v)
                    n += 1
            for field in ("inputs", "business_rules", "edge_cases"):
                raw_list = list(getattr(item, field, []) or [])
                cleaned_list, changed = _clean_str_list(raw_list)
                if changed:
                    setattr(item, field, cleaned_list)
                    n += 1
            cleaned_ac, ac_changed = _clean_acceptance(getattr(item, "acceptance_criteria", []))
            if ac_changed:
                item.acceptance_criteria = cleaned_ac
                n += 1
            return n

        def _clean_json_strings(val: Any) -> Tuple[Any, int]:
            """递归清洗冻结骨架里的文本事实（冻结设定是在 Step2 写出的，可能夹带实现词）。"""
            if isinstance(val, str):
                cleaned = _clean_text(val)
                return cleaned, int(cleaned != val)
            if isinstance(val, list):
                out, n = [], 0
                for x in val:
                    c, k = _clean_json_strings(x)
                    out.append(c)
                    n += k
                return out, n
            if isinstance(val, dict):
                out_d, n = {}, 0
                for k, v in val.items():
                    c, m = _clean_json_strings(v)
                    out_d[k] = c
                    n += m
                return out_d, n
            return val, 0

        def _clean_acceptance(val: Any) -> Tuple[List[str], bool]:
            """验收标准是 List[str]，必须逐元素清洗并保持列表类型，绝不能 str() 整体替换。"""
            if isinstance(val, list):
                cleaned_list = [_clean_text(str(x or "")) for x in val]
                return cleaned_list, cleaned_list != val
            # 兼容历史脏数据：若已是字符串则转为单元素列表，保证落盘后仍满足 schema
            raw = str(val or "")
            cleaned = _clean_text(raw)
            return ([cleaned] if cleaned else []), True

        # 锁外执行清洗、节奏校准、Tree Reduce 与整表复述 LLM 调用
        fixes_applied = self._declare_missing_symbols(candidate, _last.issues if _last else [])
        # 0. 冻结骨架自身若含引擎名/占位词，tree_reduce 会把它抄进需求表；先在副本上洗净再归并
        _sk = candidate.step2.frozen_skeleton
        if _sk is not None:
            _sk_data, _sk_changed = _clean_json_strings(_sk.model_dump(mode="json"))
            if _sk_changed:
                candidate.step2.frozen_skeleton = _sk.__class__.model_validate(_sk_data)
                fixes_applied += _sk_changed
        # 1. 清理系统 5 槽位缺失、占位词与底层技术实现黑名单
        for sf in candidate.step3.system_fills.values():
            title = sf.system_deliverable.title or sf.sys_id
            defaults = {
                "entry_trigger": f"玩家进入「{title}」对应情境并触发核心交互时开启。",
                "core_rules": f"围绕「{title}」执行核心操作与代价权衡循环。",
                "win_exit": f"完成「{title}」当轮目标并推进局势或收获关键反馈。",
                "fail_exit": f"在「{title}」中失误或资源失控时承受明确惩罚并进入补救状态。",
                "acceptance_oracle": f"玩家可在 10 秒内看懂「{title}」的触发条件、操作反馈与胜负结果。",
            }
            for slot_name, fallback in defaults.items():
                raw_val = str(getattr(sf, slot_name, "") or "").strip()
                cleaned = _clean_text(raw_val) if raw_val else fallback
                if cleaned != raw_val:
                    setattr(sf, slot_name, cleaned)
                    fixes_applied += 1
            for slot_name in ("anchor_heading", "experience_intent", "anchor_polish_note"):
                raw_val = str(getattr(sf, slot_name, "") or "")
                cleaned = _clean_text(raw_val)
                if cleaned != raw_val:
                    setattr(sf, slot_name, cleaned)
                    fixes_applied += 1
            fixes_applied += _clean_deliverable(sf.system_deliverable)
            for common_item in sf.common_deliverables:
                fixes_applied += _clean_deliverable(common_item)
        for rule in candidate.step3.system_interaction_matrix:
            for field in ("concurrent_trigger", "resolution_rule"):
                raw_val = str(getattr(rule, field, "") or "")
                cleaned = _clean_text(raw_val)
                if cleaned != raw_val:
                    setattr(rule, field, cleaned)
                    fixes_applied += 1

        # 2. 清理场景填写与跨部门交付项中的占位词/黑名单
        for wf in candidate.step3.world_fills.values():
            new_beats = [_clean_text(b) for b in wf.emotion_beats]
            if new_beats != wf.emotion_beats:
                wf.emotion_beats = new_beats
                fixes_applied += 1
            for item in wf.deliverables:
                fixes_applied += _clean_deliverable(item)

        # 2.5 重复 req_id 去重（多 SYS 的 common_deliverables 常撞号）+ 模板 Canon 与种子对齐
        _seen_req = set()
        for sf in candidate.step3.system_fills.values():
            for item in list(sf.common_deliverables) + [sf.system_deliverable]:
                rid = str(getattr(item, "req_id", "") or "")
                if rid and rid in _seen_req:
                    base_rid = rid
                    n = 2
                    while f"{base_rid}-{n}" in _seen_req:
                        n += 1
                    item.req_id = f"{base_rid}-{n}"
                    fixes_applied += 1
                    rid = item.req_id
                if rid:
                    _seen_req.add(rid)
        for wf in candidate.step3.world_fills.values():
            for item in wf.deliverables:
                rid = str(getattr(item, "req_id", "") or "")
                if rid and rid in _seen_req:
                    n = 2
                    while f"{rid}-{n}" in _seen_req:
                        n += 1
                    item.req_id = f"{rid}-{n}"
                    fixes_applied += 1
                    rid = item.req_id
                if rid:
                    _seen_req.add(rid)
        for entry in candidate.canon_entries:
            facts = " ".join(entry.immutable_facts or [])
            if "高收益捷径" in facts or "代价守恒" in (entry.name or ""):
                entry.name = "种子核心不变量"
                entry.immutable_facts = [
                    "核心体验、胜负条件与范围边界以种子定义为准；不得派生与种子冲突的失败、代价或额外系统。"
                ]
                fixes_applied += 1

        # 3. 节奏与前 5 分钟概念预算校准
        clamp_pacing_budget(
            candidate.step2.frozen_skeleton,
            max_first_5min_concepts=int(policy.get("max_first_5min_concepts", 3)),
            max_anchor_systems=int(policy.get("max_anchor_systems", 2)),
        )

        candidate.step4_patch_rounds += 1
        tree_reduce(candidate.boundary, candidate.step2.frozen_skeleton, candidate.step3)
        generate_whole_table_echoes(
            candidate.boundary,
            candidate.step3,
            self.registry,
            skeleton=candidate.step2.frozen_skeleton,
            emit=emit,
        )
        for d, echo in candidate.step3.understanding_echoes.items():
            if d in candidate.step3.reduced_requirements:
                candidate.step3.reduced_requirements[d]["understanding_echo"] = echo.model_dump(mode="json")

        # 4. 语义修复：lead_designer 针对体验类 issue 产出真实正文（deliverable_patches /
        # system_slot_patches）或 echo/canon 补丁。若改动了源交付物/系统槽位，立即重跑
        # tree_reduce 同步更新 MASTER_GDD.md 与 *_requirements.yaml；再同步改写过的 echoes。
        if _semantic_issues:
            sem_applied, content_patched = self._apply_step4_semantic_fix(candidate, _semantic_issues, emit)
            fixes_applied += sem_applied
            if content_patched:
                tree_reduce(candidate.boundary, candidate.step2.frozen_skeleton, candidate.step3)
                for d, echo in candidate.step3.understanding_echoes.items():
                    if d in candidate.step3.reduced_requirements:
                        candidate.step3.reduced_requirements[d]["understanding_echo"] = echo.model_dump(mode="json")
        self._validate_session(candidate)
        content_fingerprint_after = self._step4_source_content_fingerprint(candidate)

        with self._lock:
            fresh = self.get_session(project_id)
            self._require_unchanged(fresh, base_token, project_id)
            self._append_event(
                candidate,
                "STEP4_AUTO_FIXED",
                payload={
                    "patch_round": candidate.step4_patch_rounds,
                    "fixes_applied": fixes_applied,
                    "source_content_changed": content_fingerprint_after != content_fingerprint_before,
                },
            )
            self._save_session(candidate)
        safe_emit(emit, "lead_designer", "", kind="message", step="step4", text=f"已完成 {fixes_applied} 处自动化完善，交由体检员复检！", tag="修补完成")
        session_after, new_report = self.step4_run_audit(project_id, stream_id=stream_id)

        # Anti-fake-green guard (F3): if previous report had substantive content BLOCKING
        # issues (e.g. core setting / deliverable scope drift), auto-fix made ZERO real change
        # to MASTER_GDD.md / stage_deliverables / gdd_index, and re-audit falsely flipped to
        # passed=True, refuse the silent pass and retain the unresolved BLOCKING issues.
        if (
            _prev_substantive_blocking
            and content_fingerprint_after == content_fingerprint_before
            and new_report.passed
        ):
            retained_issues: List[AuditIssue] = []
            for idx_r, prev_iss in enumerate(_prev_substantive_blocking, start=1):
                note = "（自动修复未实际改动对应需求正文，保留该阻断问题；请人工修订或回退调整 Step 1/2 设定）"
                msg = prev_iss.message if note in prev_iss.message else f"{prev_iss.message}{note}"
                retained_issues.append(
                    prev_iss.model_copy(
                        update={
                            "issue_id": f"AUD-R{new_report.round_index}-RET-{idx_r:02d}",
                            "severity": "BLOCKING",
                            "message": msg,
                        }
                    )
                )
            with self._lock:
                sess_fix = self.get_session(project_id)
                latest_rep = sess_fix.step4_reports[-1]
                latest_rep.issues = list(latest_rep.issues) + retained_issues
                latest_rep.passed = False
                latest_rep.mechanical_checks["feasibility_cold_reader_audit"] = False
                latest_rep.auditor_notes = (
                    f"{latest_rep.auditor_notes} " if latest_rep.auditor_notes else ""
                ) + "自动修复未改动实际需求正文，已拦下假通过并保留未解决的阻断问题。"
                if sess_fix.step4_patch_rounds >= max_rounds:
                    latest_rep.fuse_tripped_for_human = True
                sess_fix.stage = DeliberationStage.STEP4_AUDITED
                self._append_event(
                    sess_fix,
                    "STEP4_AUTO_FIX_UNRESOLVED_BLOCKING_RETAINED",
                    payload={
                        "patch_round": sess_fix.step4_patch_rounds,
                        "retained_codes": [i.code for i in retained_issues],
                    },
                )
                self._save_session(sess_fix)
                return sess_fix, latest_rep
        return session_after, new_report

    @staticmethod
    def _is_step4_echo_or_canon_issue(issue: AuditIssue) -> bool:
        """True when a 4B issue exclusively targets understanding_echoes or canon_entries."""
        code = str(getattr(issue, "code", "") or "").upper()
        tpath = str(getattr(issue, "target_tree_path", "") or "").strip()
        tpath_low = tpath.lower()
        if code.startswith("ECHO_") or code.startswith("CANON_"):
            return True
        if (
            tpath_low.startswith("step3d")
            or "understanding_echo" in tpath_low
            or tpath_low.startswith("canon")
        ):
            return True
        return False

    @staticmethod
    def _step4_source_content_fingerprint(sess: DeliberationSession) -> str:
        """Deterministic hash of substantive GDD/requirements content (excluding echoes)."""
        req_core: Dict[str, Any] = {}
        for disc, tbl in sorted((sess.step3.reduced_requirements or {}).items()):
            if not isinstance(tbl, dict):
                continue
            req_core[disc] = {
                k: v for k, v in tbl.items() if k != "understanding_echo"
            }
        payload = {
            "master_gdd": sess.step3.reduced_master_gdd_md,
            "gdd_index": sess.step3.reduced_gdd_index,
            "requirements": req_core,
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _apply_step4_semantic_fix(
        self,
        candidate: DeliberationSession,
        semantic_issues: List[AuditIssue],
        emit: Optional[LiveEmitter],
    ) -> Tuple[int, bool]:
        """调用 lead_designer 对语义类 issue 产出 JSON 补丁并应用。

        支持改写：
        - ``echo_summaries`` / ``canon_facts``（理解复述与 Canon）；
        - ``deliverable_patches`` / ``system_slot_patches``（真实需求条目与系统核心规则槽位）。
        严禁只粉饰理解复述而放任正文越界：返回 ``(applied_count, source_content_changed)``。
        """
        try:
            adp = self.registry.get("lead_designer")
            safe_emit(emit, "lead_designer", adp, kind="typing", step="step4", text="正在按体检意见改写需求正文、理解复述与 Canon…")
            deliverable_index: Dict[str, Any] = {}
            for sf in candidate.step3.system_fills.values():
                deliverable_index[sf.system_deliverable.req_id] = sf.system_deliverable
                for cd in sf.common_deliverables:
                    deliverable_index[cd.req_id] = cd
            for wf in candidate.step3.world_fills.values():
                for item in wf.deliverables:
                    deliverable_index[item.req_id] = item

            resp = adp.invoke(
                "step4_semantic_fix",
                (
                    "你是主策划，负责按体检员意见做最小化语义修复。"
                    "逐条对照 issues 的 suggested_fix 改写方向，修改 issue 指向的真实对象："
                    "若问题出在核心规则/需求正文（如越界设定、多余系统），必须在 system_slot_patches 或 deliverable_patches 中真实修改对应条目，"
                    "绝不可只改 understanding_echoes 掩盖正文冲突！"
                    "若问题仅出在复述或 Canon，修改 echo_summaries 或 canon_facts。"
                    "所有改写必须与 seed_idea 严格对齐，不得派生种子中不存在的功能、系统或情绪误导。"
                    "payload.frozen_skeleton 是冻结的设定原文：复述或改写里出现的专名、门禁句、评语、候选词、按钮短词与规则事实，"
                    "必须逐字引用其中已定稿的原句，不得另造同义句、换字或引入冻结骨架中不存在的新说法；"
                    "若某工种表内文字与冻结骨架冲突，以冻结骨架为准改写。"
                    "未提及的对象一律不要出现在补丁里；若越界设定涉及核心骨架无法仅靠文字补丁消除，请输出空对象交人工裁决。"
                    '严格只输出一个合法 JSON 对象：{"echo_summaries": {discipline: 新summary}, '
                    '"canon_facts": {canon_id: [facts]}, '
                    '"system_slot_patches": {sys_id_or_gdd_id: {"entry_trigger"|"core_rules"|"win_exit"|"fail_exit"|"acceptance_oracle": str}}, '
                    '"deliverable_patches": {req_id: {"title"?: str, "deliverable_spec"?: str, "business_rules"?: [str], "edge_cases"?: [str], "acceptance_criteria"?: [str]}}}；'
                    "无需修改的键省略，全部无需修改时输出空对象。"
                ),
                {
                    "project_id": candidate.boundary.project_id if candidate.boundary else "",
                    "seed_idea": candidate.boundary.seed_idea if candidate.boundary else "",
                    "boundary_negatives": list(getattr(candidate.boundary, "negatives", None) or []) if candidate.boundary else [],
                    "issues": [
                        {
                            "code": i.code,
                            "severity": i.severity,
                            "target_tree_path": i.target_tree_path,
                            "message": i.message,
                            "suggested_fix": i.suggested_fix,
                        }
                        for i in semantic_issues
                    ],
                    "understanding_echoes": {
                        str(k): v.model_dump(mode="json") for k, v in candidate.step3.understanding_echoes.items()
                    },
                    "canon_entries": [c.model_dump(mode="json") for c in candidate.canon_entries],
                    "system_slots": {
                        sf.sys_id: {
                            "gdd_id": sf.gdd_id,
                            "entry_trigger": sf.entry_trigger,
                            "core_rules": sf.core_rules,
                            "win_exit": sf.win_exit,
                            "fail_exit": sf.fail_exit,
                            "acceptance_oracle": sf.acceptance_oracle,
                        }
                        for sf in candidate.step3.system_fills.values()
                    },
                    "deliverables": {
                        rid: {
                            "title": getattr(item, "title", ""),
                            "tree_path": getattr(item, "tree_path", ""),
                            "deliverable_spec": getattr(item, "deliverable_spec", ""),
                            "business_rules": list(getattr(item, "business_rules", []) or []),
                            "acceptance_criteria": list(getattr(item, "acceptance_criteria", []) or []),
                        }
                        for rid, item in deliverable_index.items()
                    },
                    "frozen_skeleton": (
                        candidate.step2.frozen_skeleton.model_dump(mode="json")
                        if candidate.step2.frozen_skeleton is not None else None
                    ),
                },
            )
            if not resp.ok:
                return 0, False
            patch = resp.payload if isinstance(resp.payload, dict) else {}
            applied = 0
            source_changed = False
            sys_slot_patches = patch.get("system_slot_patches")
            if isinstance(sys_slot_patches, dict):
                by_gdd = {sf.gdd_id: sf for sf in candidate.step3.system_fills.values() if getattr(sf, "gdd_id", None)}
                for target_key, slots in sys_slot_patches.items():
                    sf = candidate.step3.system_fills.get(target_key) or by_gdd.get(target_key)
                    if sf is None or not isinstance(slots, dict):
                        continue
                    for slot_name in ("entry_trigger", "core_rules", "win_exit", "fail_exit", "acceptance_oracle"):
                        new_val = slots.get(slot_name)
                        if isinstance(new_val, str) and new_val.strip() and new_val.strip() != str(getattr(sf, slot_name, "") or "").strip():
                            setattr(sf, slot_name, new_val.strip())
                            applied += 1
                            source_changed = True
            deliv_patches = patch.get("deliverable_patches")
            if isinstance(deliv_patches, dict):
                for rid, fields in deliv_patches.items():
                    target_item = deliverable_index.get(rid)
                    if target_item is None or not isinstance(fields, dict):
                        continue
                    for str_field in ("title", "deliverable_spec"):
                        if hasattr(target_item, str_field) and isinstance(fields.get(str_field), str):
                            nv = fields[str_field].strip()
                            if nv and nv != str(getattr(target_item, str_field, "") or "").strip():
                                setattr(target_item, str_field, nv)
                                applied += 1
                                source_changed = True
                    for list_field in ("business_rules", "edge_cases", "acceptance_criteria"):
                        if hasattr(target_item, list_field) and isinstance(fields.get(list_field), list):
                            cleaned_list = [str(x).strip() for x in fields[list_field] if str(x).strip()]
                            if cleaned_list and cleaned_list != list(getattr(target_item, list_field, []) or []):
                                setattr(target_item, list_field, cleaned_list)
                                applied += 1
                                source_changed = True
            echo_summaries = patch.get("echo_summaries")
            if isinstance(echo_summaries, dict):
                for disc, new_summary in echo_summaries.items():
                    echo = candidate.step3.understanding_echoes.get(disc)
                    if echo is None or not isinstance(new_summary, str) or not new_summary.strip():
                        continue
                    echo.summary = new_summary.strip()
                    # generate_whole_table_echoes 已先行整表重写 echoes，补丁在其后应用，
                    # 这里必须把改过的 echo 同步回 reduced_requirements，避免两处不一致
                    if disc in candidate.step3.reduced_requirements:
                        candidate.step3.reduced_requirements[disc]["understanding_echo"] = echo.model_dump(mode="json")
                    applied += 1
            canon_facts = patch.get("canon_facts")
            if isinstance(canon_facts, dict):
                for canon_id, facts in canon_facts.items():
                    entry = next((c for c in candidate.canon_entries if c.canon_id == canon_id), None)
                    if entry is None or not isinstance(facts, list):
                        continue
                    cleaned = [str(f).strip() for f in facts if str(f).strip()]
                    if not cleaned:
                        continue
                    entry.immutable_facts = cleaned
                    applied += 1
            if applied:
                safe_emit(
                    emit,
                    "lead_designer",
                    adp,
                    kind="message",
                    step="step4",
                    text=f"已按体检意见完成 {applied} 处语义改写（{'含需求正文/' if source_changed else ''}理解复述 / Canon 对齐种子）。",
                    tag="语义修复",
                )
            return applied, source_changed
        except Exception:
            # 语义修复是增强手段：任何异常都不阻断主流程，保留机械修复结果
            return 0, False

    # ------------------------------------------------------------------
    # Step 5 · 导演终审首屏 / 采纳 GOLDEN_SPARK / 冻结签发交接包
    # ------------------------------------------------------------------
    def step5_get_review(self, project_id: str) -> Dict[str, Any]:
        session = self.get_session(project_id)
        summary = build_director_review_summary(session)
        summary["target_dev_hours"] = session.boundary.target_dev_hours if session.boundary else None
        return summary

    def step5_toggle_spark(self, project_id: str, *, idea_id: str, adopted: bool) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            item = next((b for b in session.backlog_ideas if b.idea_id == idea_id), None)
            if item is None:
                raise DeliberationError("ERR_SPARK_NOT_FOUND", f"未找到灵感提案 {idea_id}。")
            item.adopted_by_human = bool(adopted)
            self._save_session(session)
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

            self._apply_target_dev_hours_to_step3(session)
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
            self._append_event(
                session,
                "STEP5_HANDOFF_FROZEN",
                payload={"spec_version": session.spec_version, "handoff_dir": out_dir.as_posix(), "canonical_sha256": canonical_sha},
            )
            self._save_session(session)
            return session, out_dir, canonical_sha

    # ------------------------------------------------------------------
    # Delta RFC · 基于 .deliberation/ 树源码快照轻量重入升版
    # ------------------------------------------------------------------
    def submit_delta_rfc(self, rfc: DeltaRfcInput) -> DeliberationSession:
        reasons: Optional[Dict[str, str]] = None
        boundary_copy: Optional[Step0Boundary] = None
        p0: Optional[PillarName] = None
        reg_ang: List[Any] = []
        wild_ang: List[Any] = []
        with self._lock:
            base_snap = self.store.load_tree_snapshot_session(rfc.project_id, rfc.base_spec_version)
            if base_snap is None:
                raise DeliberationError(
                    "ERR_DELTA_BASE_NOT_FOUND",
                    f"未找到项目 {rfc.project_id} 版本 {rfc.base_spec_version} 的树源码快照，请先完成该版本冻结。",
                )
            base_token: Optional[str] = None
            if self.store.session_path(rfc.project_id).exists():
                base_token = self._session_token(self.get_session(rfc.project_id))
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
                if session.boundary and session.step2.frozen_skeleton:
                    tree_reduce(session.boundary, session.step2.frozen_skeleton, session.step3)
                session.stage = DeliberationStage.STEP3_FILLED
            elif rfc.delta_tier == "TIER_B_CHAPTER_EXTEND":
                if session.boundary is None:
                    raise DeliberationError("ERR_STEP0_MISSING", "缺少边界定义。")
                p0 = session.boundary.lead_pillars[0]
                reg_ang, wild_ang = self._angles_for_pillar(p0)
                boundary_copy = session.boundary.model_copy(deep=True)
            else:
                # TIER_C_CORE_PIVOT：回到 Step 0/1 重新定调，保留历史 ADR 供冲突核查
                session.stage = DeliberationStage.STEP0_BOUNDARY

        # 锁外执行 Delta 相关的整表复述 / 增量抽牌模型调用
        if rfc.delta_tier == "TIER_A_LOCAL_TUNING":
            if session.boundary and session.step2.frozen_skeleton:
                generate_whole_table_echoes(
                    session.boundary, session.step3, self.registry,
                    skeleton=session.step2.frozen_skeleton,
                )
                for d, echo in session.step3.understanding_echoes.items():
                    if d in session.step3.reduced_requirements:
                        session.step3.reduced_requirements[d]["understanding_echo"] = echo.model_dump(mode="json")
            assert reasons is not None
            event_type = "DELTA_RFC_TIER_A_APPLIED"
            event_payload = {
                "request_id": rfc.request_id,
                "from": rfc.base_spec_version,
                "to": new_ver,
                "impacted": sorted(reasons.keys()),
            }
        elif rfc.delta_tier == "TIER_B_CHAPTER_EXTEND":
            assert boundary_copy is not None and p0 is not None
            p_state = draw_and_screen_pillar_cards(
                boundary_copy,
                p0,
                regular_angles=reg_ang,
                wildcard_angles=wild_ang,
                registry=self.registry,
                reroll_count=1,
                upstream_pillar_summary=f"基于 {rfc.base_spec_version} 增量扩展：{rfc.requested_delta}",
            )
            session.pillar_states = [p_state]
            session.active_pillar_index = 0
            session.stage = DeliberationStage.STEP1_CARD_PICK
            event_type = "DELTA_RFC_STARTED"
            event_payload = {"request_id": rfc.request_id, "tier": rfc.delta_tier, "from": rfc.base_spec_version, "to": new_ver}
        else:
            event_type = "DELTA_RFC_STARTED"
            event_payload = {"request_id": rfc.request_id, "tier": rfc.delta_tier, "from": rfc.base_spec_version, "to": new_ver}

        self._validate_session(session)
        with self._lock:
            if base_token is None:
                if self.store.session_path(rfc.project_id).exists():
                    raise DeliberationError(
                        "ERR_CONCURRENT_MODIFICATION",
                        f"项目 {rfc.project_id} 在 Delta RFC 执行期间已被创建/修改，本次提交已中止以避免覆盖。",
                        {"project_id": rfc.project_id},
                    )
            else:
                fresh = self.get_session(rfc.project_id)
                self._require_unchanged(fresh, base_token, rfc.project_id)
            if rfc.delta_tier == "TIER_A_LOCAL_TUNING" and reasons is not None:
                self._pending_delta_reasons[rfc.project_id] = reasons
            self._append_event(
                session,
                event_type,
                payload=event_payload,
            )
            self._save_session(session)
        if rfc.delta_tier == "TIER_A_LOCAL_TUNING":
            # 自动跑一次 Step 4 硬规则审计，通过即直达 Step 5A 等待导演终审签发新版
            session, _ = self.step4_run_audit(rfc.project_id)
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

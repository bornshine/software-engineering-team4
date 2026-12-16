from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_MAGPIE_API_BASE = "http://127.0.0.1:3425/v1"

# ---------------------------------------------------------------------------
# 统一三层 5 档能力模型库（31+ 角色按能力特点合并，同时强制保持作者 vs 审者与发牌池异构）
# ---------------------------------------------------------------------------

MODEL_LIBRARY_SLOTS: List[Dict[str, Any]] = [
    {
        "slot": "architect",
        "label": "① 旗舰主脑（统筹 / 架构）",
        "trait": "全局规划、大 JSON 树骨架定型与跨工种架构仲裁，强调严格 Schema 与纯 What 抽象",
        "roles_summary": "L1 主策划/发牌A · L3 美术异构验收",
    },
    {
        "slot": "engineer",
        "label": "② 工程契约（代码 / 系统 / 判官）",
        "trait": "严格代码/脚手架/状态机实现、零写域越界、零自造 ST_*/EVT_* 标识符与可行性算账",
        "roles_summary": "L1 发牌B/判官/程序评审/系统详设 · L2 主程骨架 (TECH) 与系统开发 (SYS) · L3 程序执行",
    },
    {
        "slot": "creative",
        "label": "③ 创意叙事（发牌 / 中文文风 / 视觉企划）",
        "trait": "高发散脑洞、中文对话克制自然、美术意图清单编排与剧情分支一致",
        "roles_summary": "L1 叙事评审/叙事详设 · L2 叙事 (NAR) 与美术 (ART) · L3 叙事执行",
    },
    {
        "slot": "vision_qa",
        "label": "④ 视觉与异构审校（看图 / 防放水 QA）",
        "trait": "必须与主脑/工程/创意跨厂商异构，支持视觉看图、抓作弊与严格逐字引用原文",
        "roles_summary": "L1 发牌C/玩家与美术评审/美术详设/体检员 · L2 独立 QA (与全部 5 个生产工种异构) · L3 美术执行与跨工种验收",
    },
    {
        "slot": "fast_utility",
        "label": "⑤ 极速轻量（分歧归类 / 音频 / 派单合流）",
        "trait": "高性价比或免费路由、低开销高 JSON 稳定性，适合高频轻量结构化任务",
        "roles_summary": "L1 分歧归类/音频详设 · L2 音频 (AUD) · L3 音频执行/分派/合流",
    },
]

# 第一层（讨论层 · 15 角色） -> 5 档槽位映射
DELIBERATION_ROLE_SLOT_MAP: Dict[str, str] = {
    "lead_designer": "architect",
    "card_pool:0": "architect",
    "card_pool:1": "engineer",
    "card_pool:2": "vision_qa",
    "feasibility_and_fusion_judge": "engineer",
    "reviewer:commercial_player": "vision_qa",
    "reviewer:narrative": "creative",
    "reviewer:tech": "engineer",
    "reviewer:art": "vision_qa",
    "conflict_triage": "fast_utility",
    "specialist:system": "engineer",
    "specialist:narrative": "creative",
    "specialist:art": "vision_qa",
    "specialist:audio": "fast_utility",
    "post_write_auditor": "vision_qa",
}

# 第二层（编排层 · 6 角色） -> 5 档槽位映射
# 注意：5 个生产工种（TECH/SYS/NAR/ART/AUD）全部与 ROLE_QA_INTEG (vision_qa) 跨厂商异构！
ORCHESTRATOR_ROLE_SLOT_MAP: Dict[str, str] = {
    "ROLE_TECH_LEAD": "engineer",
    "ROLE_SYS_DEV": "engineer",
    "ROLE_NARRATIVE": "creative",
    "ROLE_ART_2D": "creative",
    "ROLE_AUDIO": "fast_utility",
    "ROLE_QA_INTEG": "vision_qa",
}

# 第三层（执行层 · 执行/验收/分派/合流） -> 5 档槽位映射
# 注意：美术验收交叉映射到 architect，确保每个工种的「执行 vs 验收」均为跨厂商异构！
EXECUTION_DISCIPLINE_PRODUCER_SLOT: Dict[str, str] = {
    "system": "engineer",
    "narrative": "creative",
    "art": "vision_qa",
    "audio": "fast_utility",
}
EXECUTION_DISCIPLINE_REVIEWER_SLOT: Dict[str, str] = {
    "system": "vision_qa",
    "narrative": "vision_qa",
    "art": "architect",
    "audio": "vision_qa",
}
EXECUTION_SPECIAL_ROLE_SLOT: Dict[str, str] = {
    "dispatch": "fast_utility",
    "merge": "fast_utility",
}


def _magpie_spec(model: str, *, api_base: str = DEFAULT_MAGPIE_API_BASE) -> Dict[str, Any]:
    return {
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": model,
        "api_base": api_base,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
    }


MODEL_LIBRARY_PRESETS: Dict[str, Dict[str, Any]] = {
    "magpie_free_economy": {
        "id": "magpie_free_economy",
        "name": "方案 A · Magpie 免费路由组优先（推荐省钱）",
        "description": "4 档主力走 Magpie auto/* 临期免费路由组 + 轻量位用 0 消耗免费混元（5 家厂商完全异构，全实测通过）",
        "slots": {
            "architect": _magpie_spec("auto/step-5"),
            "engineer": _magpie_spec("auto/deepseek-v4.1-flash"),
            "creative": _magpie_spec("auto/kimi-k3.1-pro"),
            "vision_qa": _magpie_spec("auto/glm-5.4"),
            "fast_utility": _magpie_spec("workbuddy/hy4flash-free"),
        },
    },
    "magpie_free_plus_haiku": {
        "id": "magpie_free_plus_haiku",
        "name": "方案 A+ · 免费路由主力 + Haiku 极速视觉审校",
        "description": "生产端全走 Magpie 免费路由组，独立 QA/视觉审校位用 opencode-go/claude-haiku-5-5（秒回+真异构）",
        "slots": {
            "architect": _magpie_spec("auto/step-5"),
            "engineer": _magpie_spec("auto/deepseek-v4.1-flash"),
            "creative": _magpie_spec("auto/kimi-k3.1-pro"),
            "vision_qa": _magpie_spec("opencode-go/claude-haiku-5-5"),
            "fast_utility": _magpie_spec("workbuddy/hy4flash-free"),
        },
    },
    "magpie_fast_demo": {
        "id": "magpie_fast_demo",
        "name": "方案 B · 答辩演示极速版",
        "description": "核心节点选用实测最快的海外旗舰（单次 <15s），轻量/创意继续走免费路由组控成本",
        "slots": {
            "architect": _magpie_spec("opencode-go/gpt-6-luna"),
            "engineer": _magpie_spec("opencode-go/claude-haiku-5-5"),
            "creative": _magpie_spec("auto/step-5"),
            "vision_qa": _magpie_spec("opencode-go/gemini-4-argon"),
            "fast_utility": _magpie_spec("auto/deepseek-v4.1-flash"),
        },
    },
}

DEFAULT_PRESET_ID = "magpie_free_economy"


def default_env_for_provider(provider: str) -> str:
    p = (provider or "").strip().lower()
    if p == "magpie":
        return "MAGPIE_API_KEY"
    if p in ("google", "gemini-cli"):
        return "GEMINI_API_KEY"
    if p in ("anthropic", "claude-cli"):
        return "ANTHROPIC_API_KEY"
    if p == "deepseek":
        return "DEEPSEEK_API_KEY"
    return "OPENAI_API_KEY"


def normalize_slot_spec(spec: Dict[str, Any], *, fallback_base: str = DEFAULT_MAGPIE_API_BASE) -> Dict[str, Any]:
    adapter = str(spec.get("adapter", "api")).strip().lower()
    if adapter not in ("mock", "api", "cli"):
        adapter = "api"
    provider = str(spec.get("provider", "magpie" if adapter == "api" else "mock")).strip().lower()
    if adapter == "cli" and provider not in ("codex-cli", "claude-cli", "gemini-cli"):
        provider = str(spec.get("runtime", "codex-cli")).strip().lower() or "codex-cli"
    runtime = str(spec.get("runtime", provider if adapter == "cli" else "codex-cli")).strip() or "codex-cli"
    model = str(spec.get("model", "")).strip()
    api_base = str(spec.get("api_base") or "").strip()
    if adapter == "api" and provider == "magpie" and not api_base:
        api_base = (os.environ.get("MAGPIE_BASE_URL") or fallback_base).strip().rstrip("/")
    api_key_env = str(spec.get("api_key_env") or default_env_for_provider(runtime if adapter == "cli" else provider)).strip()
    api_key = str(spec.get("api_key") or "").strip()
    return {
        "adapter": adapter,
        "provider": provider or ("codex-cli" if adapter == "cli" else "magpie"),
        "runtime": runtime,
        "model": model,
        "api_base": api_base,
        "api_key_env": api_key_env or "MAGPIE_API_KEY",
        "api_key": api_key,
    }


def _to_execution_model_spec(slot_spec: Dict[str, Any]) -> Dict[str, Any]:
    """将统一模型库槽位规格转换为第三层 execution_ai.Model 兼容字典。"""
    adapter = slot_spec["adapter"]
    provider = slot_spec["provider"]
    if adapter == "mock":
        return {
            "adapter": "mock",
            "provider": "mock",
            "model": "",
            "api_base": "",
            "api_key_env": "OPENAI_API_KEY",
        }
    if adapter == "cli":
        rt = slot_spec["runtime"] if slot_spec["runtime"] in ("codex-cli", "claude-cli", "gemini-cli") else "codex-cli"
        out: Dict[str, Any] = {
            "adapter": "cli",
            "provider": rt,
            "model": slot_spec["model"],
            "api_base": "",
            "api_key_env": slot_spec["api_key_env"] or default_env_for_provider(rt),
        }
        if slot_spec.get("api_key"):
            out["api_key"] = slot_spec["api_key"]
        return out
    exec_provider = provider if provider in ("magpie", "openai", "deepseek", "google", "anthropic", "compatible") else "compatible"
    out = {
        "adapter": "api",
        "provider": exec_provider,
        "model": slot_spec["model"],
        "api_base": slot_spec["api_base"] or (DEFAULT_MAGPIE_API_BASE if exec_provider == "magpie" else ""),
        "api_key_env": slot_spec["api_key_env"] or default_env_for_provider(exec_provider),
    }
    if slot_spec.get("api_key"):
        out["api_key"] = slot_spec["api_key"]
    return out


class ModelLibraryStore:
    """跨三层共享的 5 档模型库持久化与展开控制器（本地持久化，不污染 Git）。"""

    def __init__(self, settings_path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self.settings_path = settings_path
        self.active_preset: str = DEFAULT_PRESET_ID
        self._slots: Dict[str, Dict[str, Any]] = copy.deepcopy(MODEL_LIBRARY_PRESETS[DEFAULT_PRESET_ID]["slots"])
        self._load()

    def _load(self) -> None:
        if self.settings_path is None or not self.settings_path.exists():
            return
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return
            if isinstance(saved.get("active_preset"), str):
                self.active_preset = saved["active_preset"]
            slots = saved.get("slots")
            if isinstance(slots, dict):
                for meta in MODEL_LIBRARY_SLOTS:
                    sid = meta["slot"]
                    if sid in slots and isinstance(slots[sid], dict):
                        merged = dict(self._slots[sid])
                        merged.update(slots[sid])
                        self._slots[sid] = normalize_slot_spec(merged)
        except Exception:
            pass

    def _save(self) -> None:
        if self.settings_path is None:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_preset": self.active_preset,
            "slots": self._slots,
        }
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._load()
            slots_out: List[Dict[str, Any]] = []
            for meta in MODEL_LIBRARY_SLOTS:
                sid = meta["slot"]
                spec = self._slots[sid]
                is_local = spec["adapter"] == "api" and (
                    spec["provider"] == "magpie" or spec["api_base"].startswith(("http://127.0.0.1", "http://localhost"))
                )
                has_key = bool(spec.get("api_key") or os.environ.get(spec["api_key_env"], "").strip() or is_local)
                slots_out.append(
                    {
                        **meta,
                        "adapter": spec["adapter"],
                        "provider": spec["provider"],
                        "runtime": spec["runtime"],
                        "model": spec["model"],
                        "api_base": spec["api_base"],
                        "api_key_env": spec["api_key_env"],
                        "has_api_key": has_key,
                    }
                )
            presets_out = [
                {
                    "id": p["id"],
                    "name": p["name"],
                    "description": p["description"],
                    "slots": {k: {fk: fv for fk, fv in v.items() if fk != "api_key"} for k, v in p["slots"].items()},
                }
                for p in MODEL_LIBRARY_PRESETS.values()
            ]
            return {
                "active_preset": self.active_preset,
                "slots": slots_out,
                "presets": presets_out,
                "mappings": {
                    "deliberation": dict(DELIBERATION_ROLE_SLOT_MAP),
                    "orchestrator": dict(ORCHESTRATOR_ROLE_SLOT_MAP),
                    "execution": {
                        "producers": dict(EXECUTION_DISCIPLINE_PRODUCER_SLOT),
                        "reviewers": dict(EXECUTION_DISCIPLINE_REVIEWER_SLOT),
                        "special": dict(EXECUTION_SPECIAL_ROLE_SLOT),
                    },
                },
            }

    def update(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            preset_id = str(payload.get("preset_id") or "").strip()
            if preset_id and preset_id in MODEL_LIBRARY_PRESETS:
                self.active_preset = preset_id
                base_slots = copy.deepcopy(MODEL_LIBRARY_PRESETS[preset_id]["slots"])
                for sid, spec in base_slots.items():
                    old_key = self._slots.get(sid, {}).get("api_key", "")
                    if not spec.get("api_key") and old_key and self._slots.get(sid, {}).get("provider") == spec.get("provider"):
                        spec["api_key"] = old_key
                    self._slots[sid] = normalize_slot_spec(spec)
            elif "active_preset" in payload and isinstance(payload["active_preset"], str):
                self.active_preset = payload["active_preset"]

            slots_in = payload.get("slots")
            if isinstance(slots_in, list):
                slots_in = {str(x.get("slot", "")): x for x in slots_in if isinstance(x, dict)}
            if isinstance(slots_in, dict):
                changed_custom = False
                for meta in MODEL_LIBRARY_SLOTS:
                    sid = meta["slot"]
                    item = slots_in.get(sid)
                    if not isinstance(item, dict):
                        continue
                    merged = dict(self._slots[sid])
                    for field in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if field in item and item[field] is not None:
                            merged[field] = item[field]
                    if item.get("clear_api_key"):
                        merged["api_key"] = ""
                    elif item.get("api_key"):
                        merged["api_key"] = str(item["api_key"]).strip()
                    self._slots[sid] = normalize_slot_spec(merged)
                    changed_custom = True
                if changed_custom and not preset_id:
                    self.active_preset = "custom"

            self._save()
            return self.get_snapshot()

    def expand_deliberation_agents(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._load()
            out: List[Dict[str, Any]] = []
            for role_key, slot_id in DELIBERATION_ROLE_SLOT_MAP.items():
                spec = dict(self._slots[slot_id])
                spec["key"] = role_key
                out.append(spec)
            return out

    def expand_orchestrator_workers(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._load()
            out: List[Dict[str, Any]] = []
            for role_key, slot_id in ORCHESTRATOR_ROLE_SLOT_MAP.items():
                spec = dict(self._slots[slot_id])
                spec["key"] = role_key
                out.append(spec)
            return out

    def expand_execution_roster(
        self,
        existing_roster: Optional[Dict[str, Any]] = None,
        *,
        mode: str = "api",
    ) -> Dict[str, Any]:
        with self._lock:
            self._load()
            producers_in = (existing_roster or {}).get("producers")
            if not isinstance(producers_in, list) or len(producers_in) < 4:
                producers_in = [{"id": d, "discipline": d} for d in ("system", "narrative", "art", "audio")]
            producers: List[Dict[str, Any]] = []
            for p in producers_in:
                disc = str(p.get("discipline", "system"))
                slot_id = EXECUTION_DISCIPLINE_PRODUCER_SLOT.get(disc, "engineer")
                spec = _to_execution_model_spec(self._slots[slot_id])
                producers.append({"id": str(p.get("id", disc)), "discipline": disc, **spec})
            reviewers = {
                disc: _to_execution_model_spec(self._slots[slot_id])
                for disc, slot_id in EXECUTION_DISCIPLINE_REVIEWER_SLOT.items()
            }
            return {
                "mode": "mock" if mode == "mock" else "api",
                "producers": producers,
                "reviewers": reviewers,
                "dispatch": _to_execution_model_spec(self._slots[EXECUTION_SPECIAL_ROLE_SLOT["dispatch"]]),
                "merge": _to_execution_model_spec(self._slots[EXECUTION_SPECIAL_ROLE_SLOT["merge"]]),
            }


# ---------------------------------------------------------------------------
# 第一层（讨论层）模型池 + 智能能力路由（接入池与调度层解耦，支持任意数量模型）
# ---------------------------------------------------------------------------

POOL_TAG_LABELS: Dict[str, str] = {
    "fast": "极速",
    "architect": "架构统筹",
    "code": "系统逻辑",
    "gameplay": "玩法",
    "narrative": "叙事文案",
    "creative": "创意发散",
    "art": "视觉审美",
    "vision": "看图",
    "audio": "音频声景",
    "review": "审校挑刺",
    "triage": "轻量归类",
    "image": "图像生成",
    "audio_gen": "音频生成",
}

POOL_STRATEGIES: List[Dict[str, str]] = [
    {
        "id": "free_diverse",
        "name": "多模型智能分配",
        "desc": "优先免费额度模型，自动按专长与跨厂商异构分配至发牌、圆桌评审与体检环节",
    },
    {
        "id": "speed_first",
        "name": "极速响应优先",
        "desc": "全流程优先调度低延迟模型，发牌与评审节奏最快",
    },
    {
        "id": "single_model",
        "name": "单模型全托管",
        "desc": "仅使用 1 个选定主力模型托管全部环节，适合只配了一个接口的用户",
    },
]

# 仅列出经实测在 Magpie auto/* 免费路由组稳定返回、跨 7 大厂商的默认模型池
DEFAULT_MODEL_POOL: List[Dict[str, Any]] = [
    {
        "id": "magpie::auto/step-5",
        "label": "Step-5",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/step-5",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "stepfun",
        "modality": "chat",
        "tags": ["fast", "architect", "narrative", "gameplay"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/deepseek-v4.1-flash",
        "label": "DeepSeek V4.1 Flash",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/deepseek-v4.1-flash",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "deepseek",
        "modality": "chat",
        "tags": ["fast", "code", "gameplay", "review"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/minimax-m4",
        "label": "MiniMax M4",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/minimax-m4",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "minimax",
        "modality": "chat",
        "tags": ["narrative", "creative"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/glm-5.4",
        "label": "GLM-5.4",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/glm-5.4",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "zhipu",
        "modality": "chat",
        "tags": ["fast", "review", "art", "vision"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/qwen3.8-max",
        "label": "Qwen 3.8 Max",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/qwen3.8-max",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "qwen",
        "modality": "chat",
        "tags": ["architect", "art", "narrative", "review"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/qwen3.8-flash",
        "label": "Qwen 3.8 Flash",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/qwen3.8-flash",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "qwen",
        "modality": "chat",
        "tags": ["fast", "audio", "triage"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/mimo-v2.6-pro",
        "label": "MiMo V2.6 Pro",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/mimo-v2.6-pro",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "xiaomi",
        "modality": "chat",
        "tags": ["fast", "review", "gameplay", "creative"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/glm-5-turbo",
        "label": "GLM-5 Turbo",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/glm-5-turbo",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "zhipu",
        "modality": "chat",
        "tags": ["fast", "art", "creative"],
        "free_priority": True,
        "enabled": True,
    },
    {
        "id": "magpie::auto/kimi-k3",
        "label": "Kimi K3",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "codex-cli",
        "model": "auto/kimi-k3",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "moonshot",
        "modality": "chat",
        "tags": ["narrative", "architect"],
        "free_priority": True,
        "enabled": True,
    },
]

# 已知失效/区域受限的网关模型黑名单，避免一键同步把报错模型自动启用进池子
GATEWAY_SKIP_PATTERNS = ("muse-ember", "deepseek-flash", "subq-savant", "iceman-contributor", "beam-contributor")

DELIBERATION_ROUTING_ROLES: List[Dict[str, Any]] = [
    {
        "key": "lead_designer",
        "group": "统筹与大纲",
        "label": "主策划（定界 / 大纲起草与合稿）",
        "prefer_tags": ["architect", "fast"],
        "avoid_same_vendor_as": [],
    },
    {
        "key": "card_pool:0",
        "group": "创意发牌池",
        "label": "发牌通道 A（极速发散）",
        "prefer_tags": ["fast", "architect", "narrative"],
        "avoid_same_vendor_as": [],
        "require_fast": True,
    },
    {
        "key": "card_pool:1",
        "group": "创意发牌池",
        "label": "发牌通道 B（极速发散）",
        "prefer_tags": ["fast", "code", "gameplay"],
        "avoid_same_vendor_as": ["card_pool:0"],
        "require_fast": True,
    },
    {
        "key": "card_pool:2",
        "group": "创意发牌池",
        "label": "发牌通道 C（极速发散）",
        "prefer_tags": ["fast", "narrative", "creative", "art"],
        "avoid_same_vendor_as": ["card_pool:0", "card_pool:1"],
        "require_fast": True,
    },
    {
        "key": "feasibility_and_fusion_judge",
        "group": "创意发牌池",
        "label": "融合检验与定调合成",
        "prefer_tags": ["fast", "review"],
        "avoid_same_vendor_as": ["lead_designer"],
    },
    {
        "key": "reviewer:commercial_player",
        "group": "圆桌评审团",
        "label": "评审 · 玩家体验与留存",
        "prefer_tags": ["review", "creative", "fast"],
        "avoid_same_vendor_as": ["lead_designer"],
    },
    {
        "key": "reviewer:narrative",
        "group": "圆桌评审团",
        "label": "评审 · 叙事与人物动机",
        "prefer_tags": ["narrative", "creative"],
        "avoid_same_vendor_as": ["lead_designer", "reviewer:commercial_player"],
    },
    {
        "key": "reviewer:tech",
        "group": "圆桌评审团",
        "label": "评审 · 系统与工程可行性",
        "prefer_tags": ["code", "gameplay", "review"],
        "avoid_same_vendor_as": ["lead_designer", "reviewer:commercial_player", "reviewer:narrative"],
    },
    {
        "key": "reviewer:art",
        "group": "圆桌评审团",
        "label": "评审 · 美术风格与资产控量",
        "prefer_tags": ["art", "vision", "review"],
        "avoid_same_vendor_as": ["lead_designer", "reviewer:commercial_player", "reviewer:narrative", "reviewer:tech"],
    },
    {
        "key": "conflict_triage",
        "group": "圆桌评审团",
        "label": "分歧归类",
        "prefer_tags": ["fast", "triage"],
        "avoid_same_vendor_as": [],
        "require_fast": True,
    },
    {
        "key": "specialist:system",
        "group": "详细设计展开",
        "label": "详设 · 玩法与系统规则",
        "prefer_tags": ["code", "gameplay"],
        "avoid_same_vendor_as": [],
    },
    {
        "key": "specialist:narrative",
        "group": "详细设计展开",
        "label": "详设 · 叙事与场景文案",
        "prefer_tags": ["narrative", "creative"],
        "avoid_same_vendor_as": ["specialist:system"],
    },
    {
        "key": "specialist:art",
        "group": "详细设计展开",
        "label": "详设 · 美术规格与视觉",
        "prefer_tags": ["art", "vision"],
        "avoid_same_vendor_as": ["specialist:system"],
    },
    {
        "key": "specialist:audio",
        "group": "详细设计展开",
        "label": "详设 · 音频与声景",
        "prefer_tags": ["audio", "fast"],
        "avoid_same_vendor_as": [],
    },
    {
        "key": "post_write_auditor",
        "group": "质量体检",
        "label": "独立质量体检员（异构盲测）",
        "prefer_tags": ["review", "vision"],
        "avoid_same_vendor_as": ["lead_designer", "specialist:system", "specialist:narrative"],
    },
]


def infer_model_metadata(model_id: str, *, provider: str = "magpie") -> Dict[str, Any]:
    """根据模型名自动推断厂商、模态、能力标签与免费优先标志。"""
    low = (model_id or "").strip().lower()
    tail = low.split("/")[-1]
    vendor = "custom"
    for v_name, kws in (
        ("stepfun", ("step-", "stepfun")),
        ("deepseek", ("deepseek",)),
        ("minimax", ("minimax",)),
        ("zhipu", ("glm",)),
        ("qwen", ("qwen",)),
        ("xiaomi", ("mimo",)),
        ("moonshot", ("kimi",)),
        ("tencent", ("hy4", "hunyuan")),
        ("bytedance", ("doubao", "seedream")),
        ("anthropic", ("claude", "haiku", "sonnet", "opus")),
        ("openai", ("gpt-", "o1", "o3", "codex")),
        ("google", ("gemini",)),
        ("xai", ("grok",)),
    ):
        if any(k in low for k in kws):
            vendor = v_name
            break

    modality = "chat"
    if any(k in low for k in ("seedream", "flux", "dall-e", "gpt-image", "imagen", "midjourney")):
        modality = "image"
    elif any(k in low for k in ("suno", "udio", "tts", "whisper", "eleven", "stable-audio")):
        modality = "audio_gen"

    tags: List[str] = []
    if modality == "image":
        tags = ["image", "art"]
    elif modality == "audio_gen":
        tags = ["audio_gen", "audio"]
    else:
        if any(k in tail for k in ("flash", "turbo", "lite", "mini", "haiku", "fast", "step-5", "mimo-v2.6-pro", "glm-5.4")):
            tags.append("fast")
        if any(k in tail for k in ("step-5", "max", "pro", "opus", "sonnet", "gpt-6", "gpt-5", "gemini-4")):
            tags.append("architect")
        if any(k in tail for k in ("deepseek", "codex", "gpt-", "claude", "qwen")):
            tags.append("code")
            tags.append("gameplay")
        if any(k in tail for k in ("minimax", "kimi", "step-5", "claude", "doubao", "qwen3.8-max")):
            tags.append("narrative")
            tags.append("creative")
        if any(k in tail for k in ("glm", "qwen3.8-max", "gemini", "gpt-", "step-5")):
            tags.append("art")
        if any(k in tail for k in ("glm-5.4", "gemini", "gpt-6", "gpt-5", "gpt-4o", "claude", "qwen3.8-max", "doubao")):
            tags.append("vision")
        if any(k in tail for k in ("glm", "mimo", "deepseek", "qwen3.8-max", "claude", "gpt-")):
            tags.append("review")
        if any(k in tail for k in ("flash", "turbo", "lite", "mini", "hy4")):
            tags.append("audio")
            tags.append("triage")
        if not tags:
            tags = ["fast", "creative", "review"]
        tags = list(dict.fromkeys(tags))

    free_priority = low.startswith("auto/") or low.endswith("-free") or provider == "cli"
    short_label = model_id.split("/")[-1] if "/" in model_id else model_id
    return {
        "label": short_label or "自定义模型",
        "vendor": vendor,
        "modality": modality,
        "tags": tags,
        "free_priority": free_priority,
    }


def normalize_pool_entry(raw: Dict[str, Any], *, fallback_base: str = DEFAULT_MAGPIE_API_BASE) -> Dict[str, Any]:
    spec = normalize_slot_spec(raw, fallback_base=fallback_base)
    model = spec["model"] or "default"
    inferred = infer_model_metadata(model, provider=spec["provider"])
    entry_id = str(raw.get("id") or f"{spec['provider']}::{model}").strip()
    tags_raw = raw.get("tags")
    if isinstance(tags_raw, list) and tags_raw:
        tags = [str(t).strip() for t in tags_raw if str(t).strip()]
    else:
        tags = list(inferred["tags"])
    return {
        **spec,
        "id": entry_id,
        "label": str(raw.get("label") or inferred["label"]).strip(),
        "vendor": str(raw.get("vendor") or inferred["vendor"]).strip().lower(),
        "modality": str(raw.get("modality") or inferred["modality"]).strip().lower(),
        "tags": list(dict.fromkeys(tags)),
        "free_priority": bool(raw.get("free_priority", inferred["free_priority"])),
        "enabled": bool(raw.get("enabled", True)),
    }


def resolve_deliberation_routing(
    pool: List[Dict[str, Any]],
    *,
    strategy: str = "free_diverse",
    single_model_id: str = "",
    overrides: Optional[Dict[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    从当前启用的模型池自动为第一层 15 个角色解析最优分配方案：
    - 支持任意数量模型（1 个也能优雅降级，7+ 家厂商可实现真正全员异构与极速并发）；
    - 强制尽量避免主策划 vs 评审团、作者 vs 体检员落在同一厂商；
    - 返回 (routing_rows, diagnostics)，前端看到的每一行分配与后台实际生效 100% 一致。
    """
    ov = overrides or {}
    chat_enabled = [
        m for m in pool if m.get("enabled") and m.get("modality", "chat") == "chat" and m.get("adapter") != "mock"
    ]
    if not chat_enabled:
        chat_enabled = [m for m in pool if m.get("modality", "chat") == "chat"] or copy.deepcopy(DEFAULT_MODEL_POOL[:1])

    by_id = {m["id"]: m for m in chat_enabled}
    by_model = {m["model"]: m for m in chat_enabled}

    # 单模型托管策略：挑定 1 个主力模型统一负责全部角色
    single_target: Optional[Dict[str, Any]] = None
    if strategy == "single_model":
        single_target = by_id.get(single_model_id) or by_model.get(single_model_id) or chat_enabled[0]

    chosen_by_role: Dict[str, Dict[str, Any]] = {}
    usage_count: Dict[str, int] = {}
    routing_rows: List[Dict[str, Any]] = []

    def _pick_for_role(role_meta: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        role_key = role_meta["key"]
        override_ref = str(ov.get(role_key) or "").strip()
        if override_ref:
            hit = by_id.get(override_ref) or by_model.get(override_ref)
            if hit is not None:
                return hit, "manual"

        if single_target is not None:
            return single_target, "single"

        avoid_vendors = {
            chosen_by_role[k]["vendor"]
            for k in role_meta.get("avoid_same_vendor_as", [])
            if k in chosen_by_role
        }
        prefer_tags = list(role_meta.get("prefer_tags") or [])
        require_fast = bool(role_meta.get("require_fast")) or strategy == "speed_first"

        def _score(m: Dict[str, Any]) -> Tuple[float, int, str]:
            score = 0.0
            m_tags = set(m.get("tags") or [])
            if strategy == "free_diverse" and m.get("free_priority"):
                score += 6.0
            if require_fast:
                score += 12.0 if "fast" in m_tags else -10.0
            elif "fast" in m_tags:
                score += 2.0
            for idx, t in enumerate(prefer_tags):
                if t in m_tags:
                    score += max(2.0, 8.0 - idx * 2.0)
            if m.get("vendor") in avoid_vendors:
                score -= 18.0
            # 轻度负载均衡，避免多个同类角色全压在同一个模型上
            score -= usage_count.get(m["id"], 0) * 1.5
            return (score, 1 if m.get("free_priority") else 0, m["id"])

        ranked = sorted(chat_enabled, key=_score, reverse=True)
        return ranked[0], "auto"

    for r_meta in DELIBERATION_ROUTING_ROLES:
        picked, source = _pick_for_role(r_meta)
        role_key = r_meta["key"]
        chosen_by_role[role_key] = picked
        usage_count[picked["id"]] = usage_count.get(picked["id"], 0) + 1
        routing_rows.append(
            {
                "key": role_key,
                "group": r_meta["group"],
                "label": r_meta["label"],
                "model_id": picked["id"],
                "model": picked["model"],
                "model_label": picked["label"],
                "provider": picked["provider"],
                "vendor": picked["vendor"],
                "tags": list(picked.get("tags") or []),
                "source": source,
            }
        )

    enabled_vendors = sorted({m["vendor"] for m in chat_enabled})
    reviewer_vendors = {
        chosen_by_role[k]["vendor"]
        for k in ("reviewer:commercial_player", "reviewer:narrative", "reviewer:tech", "reviewer:art")
        if k in chosen_by_role
    }
    card_pool_vendors = {
        chosen_by_role[k]["vendor"]
        for k in ("card_pool:0", "card_pool:1", "card_pool:2")
        if k in chosen_by_role
    }
    auditor_hetero = (
        chosen_by_role["post_write_auditor"]["vendor"] != chosen_by_role["lead_designer"]["vendor"]
    )

    warnings: List[str] = []
    if len(chat_enabled) == 1 or strategy == "single_model":
        warnings.append("当前为单模型模式，创作与审校共用同一模型；如需独立异构评审，可切换「多模型智能分配」。")
    elif len(enabled_vendors) < 3:
        warnings.append(f"当前模型池仅覆盖 {len(enabled_vendors)} 家厂商，建议启用 3 家以上不同厂商模型以提升圆桌评审与发牌多样性。")
    if not auditor_hetero and len(enabled_vendors) >= 2:
        warnings.append("当前质量体检员与主策划落在同一厂商，建议恢复自动分配或改选异构模型。")

    diagnostics = {
        "strategy": strategy,
        "enabled_chat_models": len(chat_enabled),
        "enabled_vendors": len(enabled_vendors),
        "vendors": enabled_vendors,
        "card_pool_vendors": len(card_pool_vendors),
        "reviewer_vendors": len(reviewer_vendors),
        "auditor_heterogeneous": auditor_hetero,
        "image_models": len([m for m in pool if m.get("enabled") and m.get("modality") == "image"]),
        "audio_models": len([m for m in pool if m.get("enabled") and m.get("modality") == "audio_gen"]),
        "warnings": warnings,
    }
    return routing_rows, diagnostics


class ModelPoolStore:
    """第一层（讨论层）模型池持久化与自动能力路由管理器（不污染 Git）。"""

    def __init__(self, settings_path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self.settings_path = settings_path
        self.strategy: str = "free_diverse"
        self.single_model_id: str = DEFAULT_MODEL_POOL[0]["id"]
        self.overrides: Dict[str, str] = {}
        self.models: List[Dict[str, Any]] = [normalize_pool_entry(m) for m in copy.deepcopy(DEFAULT_MODEL_POOL)]
        self._load()

    def _load(self) -> None:
        if self.settings_path is None or not self.settings_path.exists():
            return
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return
            if saved.get("strategy") in ("free_diverse", "speed_first", "single_model"):
                self.strategy = saved["strategy"]
            if isinstance(saved.get("single_model_id"), str):
                self.single_model_id = saved["single_model_id"]
            if isinstance(saved.get("overrides"), dict):
                self.overrides = {str(k): str(v) for k, v in saved["overrides"].items() if v}
            if isinstance(saved.get("models"), list) and saved["models"]:
                self.models = [normalize_pool_entry(m) for m in saved["models"] if isinstance(m, dict)]
        except Exception:
            pass

    def _save(self) -> None:
        if self.settings_path is None:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "strategy": self.strategy,
            "single_model_id": self.single_model_id,
            "overrides": self.overrides,
            "models": self.models,
        }
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._load()
            routing, diagnostics = resolve_deliberation_routing(
                self.models,
                strategy=self.strategy,
                single_model_id=self.single_model_id,
                overrides=self.overrides,
            )
            models_out: List[Dict[str, Any]] = []
            for m in self.models:
                is_local = m["adapter"] == "api" and (
                    m["provider"] == "magpie" or m["api_base"].startswith(("http://127.0.0.1", "http://localhost"))
                )
                has_key = bool(m.get("api_key") or os.environ.get(m["api_key_env"], "").strip() or is_local)
                models_out.append({k: v for k, v in m.items() if k != "api_key"} | {"has_api_key": has_key})
            return {
                "strategy": self.strategy,
                "single_model_id": self.single_model_id,
                "overrides": dict(self.overrides),
                "strategies": list(POOL_STRATEGIES),
                "tag_labels": dict(POOL_TAG_LABELS),
                "models": models_out,
                "routing": routing,
                "diagnostics": diagnostics,
            }

    def update(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if payload.get("reset_default"):
                self.strategy = "free_diverse"
                self.single_model_id = DEFAULT_MODEL_POOL[0]["id"]
                self.overrides = {}
                self.models = [normalize_pool_entry(m) for m in copy.deepcopy(DEFAULT_MODEL_POOL)]
            if payload.get("strategy") in ("free_diverse", "speed_first", "single_model"):
                self.strategy = str(payload["strategy"])
            if isinstance(payload.get("single_model_id"), str):
                self.single_model_id = payload["single_model_id"].strip()
            if isinstance(payload.get("overrides"), dict):
                self.overrides = {str(k): str(v).strip() for k, v in payload["overrides"].items() if str(v).strip()}
            if isinstance(payload.get("models"), list) and payload["models"]:
                old_keys = {m["id"]: m.get("api_key", "") for m in self.models}
                next_models: List[Dict[str, Any]] = []
                seen_ids: set[str] = set()
                for item in payload["models"]:
                    if not isinstance(item, dict):
                        continue
                    norm = normalize_pool_entry(item)
                    if not norm.get("api_key") and not item.get("clear_api_key") and norm["id"] in old_keys:
                        norm["api_key"] = old_keys[norm["id"]]
                    if norm["id"] in seen_ids:
                        continue
                    seen_ids.add(norm["id"])
                    next_models.append(norm)
                if next_models:
                    self.models = next_models
            self._save()
            return self.get_snapshot()

    def sync_from_gateway(self, gateway_models: List[str], *, api_base: str = DEFAULT_MAGPIE_API_BASE) -> Dict[str, Any]:
        """从本机网关同步发现新的可用模型：优先导入免费 auto/* 路由组，跳过已知区域受限或失效项。"""
        with self._lock:
            self._load()
            existing_models = {m["model"] for m in self.models}
            added = 0
            for mid in gateway_models:
                clean = str(mid or "").strip()
                if not clean or clean in existing_models:
                    continue
                low = clean.lower()
                if any(bad in low for bad in GATEWAY_SKIP_PATTERNS):
                    continue
                # 默认仅自动导入免费优先的 auto/* 模型（其余付费/中转模型仍可通过手动添加接入，避免误花钱）
                if not (low.startswith("auto/") or low.endswith("-free")):
                    continue
                entry = normalize_pool_entry(
                    {
                        "adapter": "api",
                        "provider": "magpie",
                        "model": clean,
                        "api_base": api_base,
                        "api_key_env": "MAGPIE_API_KEY",
                        "enabled": True,
                    },
                    fallback_base=api_base,
                )
                self.models.append(entry)
                existing_models.add(clean)
                added += 1
            if added:
                self._save()
            snap = self.get_snapshot()
            snap["synced_added"] = added
            return snap

    def expand_deliberation_agents(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._load()
            routing, _ = resolve_deliberation_routing(
                self.models,
                strategy=self.strategy,
                single_model_id=self.single_model_id,
                overrides=self.overrides,
            )
            by_id = {m["id"]: m for m in self.models}
            out: List[Dict[str, Any]] = []
            for row in routing:
                src = by_id.get(row["model_id"]) or self.models[0]
                out.append(
                    {
                        "key": row["key"],
                        "adapter": src["adapter"],
                        "provider": src["provider"],
                        "runtime": src["runtime"],
                        "model": src["model"],
                        "api_base": src["api_base"],
                        "api_key_env": src["api_key_env"],
                        "api_key": src.get("api_key", ""),
                    }
                )
            return out

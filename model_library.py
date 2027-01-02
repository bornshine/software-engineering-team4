from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from se_contracts.model_pool import (
    BANNED_MODELS,
    ERR_MOCK_NOT_EXPLICIT,
    PoolModeError,
    atomic_write_json,
    is_banned_model,
    normalize_model_bare_name,
)
from se_llm.cli_client import CliLlmClient, resolve_cli_executable
from se_llm.http_client import (
    DEFAULT_MAGPIE_API_BASE,
    build_messages_http_request,
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    extract_llm_content,
    extract_llm_finish_reason,
    get_cached_vision_capability,
    get_local_gateway_semaphore,
    is_foreign_provider_default_base,
    is_foreign_provider_default_env,
    is_loopback_url,
    mark_vision_capability,
    normalize_http_provider,
    open_http_request,
    probe_vision_capability,
    resolve_provider_api_key,
)
from se_llm.http_limits import gateway_slot, read_body
from se_contracts import limits as _limits

logger = logging.getLogger(__name__)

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
    # v6.1: the modular-DAG architect is a first-class L2 orchestrator worker;
    # without this entry the model-library mode never exposed the role in the
    # model center / "expand workers" path.
    "ROLE_DAG_ARCHITECT": "architect",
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
    "total_qa": "architect",
}


def _magpie_spec(model: str, *, api_base: str = DEFAULT_MAGPIE_API_BASE) -> Dict[str, Any]:
    return {
        "adapter": "api",
        "provider": "magpie",
        "runtime": "api",
        "model": model,
        "api_base": api_base,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
    }


# ---------------------------------------------------------------------------
# 模型池自动发现策略（通用产品默认：开放多厂商/本地网关/本地 CLI，全局强拦截 BANNED_MODELS）：
# - 默认放行所有非禁用模型（含 Gemini / Claude / GPT / DeepSeek / Qwen / Ollama / LM Studio / 本地 CLI）；
# - 仅当调用方显式开启 opt-in 成本过滤（exclude_expensive=True / allow_cli=False / allow_non_magpie=False）时
#   才套用下方的便宜档白名单与高价模式过滤；
# - se_contracts.model_pool.BANNED_MODELS 始终无条件拦截。
# ---------------------------------------------------------------------------

CHEAP_MAGPIE_ALLOWLIST: Tuple[str, ...] = (
    "auto/deepseek-v4.1-flash",
    "auto/mimo-v2.6-flash",
    "auto/glm-5-turbo",
    "auto/qwen3.8-flash",
)

# 显式开启 exclude_expensive=True 时额外放行的上位替代模型
PREMIUM_MAGPIE_ALLOWLIST: Tuple[str, ...] = (
    "auto/qwen3.8-max",
    "auto/qwen4-max",
    "auto/glm-5.4",
    "auto/step-5",
    "auto/mimo-v2.6-pro",
)

SELECTED_MAGPIE_ALLOWLIST: Tuple[str, ...] = CHEAP_MAGPIE_ALLOWLIST + PREMIUM_MAGPIE_ALLOWLIST

# 保留导出符号作兼容；不再硬编码开发期下线的临时测试模型名，禁用模型统一由 BANNED_MODELS 管控。
UNAVAILABLE_MAGPIE_MODELS: Tuple[str, ...] = ()

# 已知贵模型 / 高价档位特征（仅在显式开启 exclude_expensive=True 时生效）
EXPENSIVE_MODEL_PATTERNS: Tuple[str, ...] = (
    "kimi-k3",
    "kimi-k2",
    "qwen3.8-max",
    "qwen3.7-plus",
    "qwen4-max",
    "step-5",
    "mimo-v2.6-pro",
    "mimo-v2.5-pro",
    "glm-5.4",
    "glm-5.3",
    "glm-5.2",
    "minimax-m4",
    "minimax-m3",
    "minimax-m2",
    "gpt-6",
    "gpt-5",
    "gpt-4",
    "gemini-4",
    "gemini-2.5-pro",
    "opus",
    "sonnet",
    "deepseek-v4-pro",
    "grok-4",
    "space-bunny",
    "longcat-2.5",
    "hy4std",
    "jev-1.14",
)

# provider/runtime 中出现这些标记一律视为本地 CLI（避免把原生 HTTP provider="gemini" 误判为 CLI）
CLI_PROVIDER_MARKERS: Tuple[str, ...] = ("cli", "claude-code")
_EXACT_CLI_PROVIDERS: Tuple[str, ...] = ("agy", "agy-cli", "codex-cli", "claude-cli", "gemini-cli", "claude-code")


def is_cli_pool_entry(entry: Dict[str, Any]) -> bool:
    """判断一个模型池候选是否为本地 CLI（adapter=cli 或 provider/runtime 含 CLI 标记）。"""
    if not isinstance(entry, dict):
        return False
    adapter = str(entry.get("adapter") or "").strip().lower()
    source_kind = str(entry.get("source_kind") or "").strip().lower()
    if adapter == "cli" or source_kind == "cli":
        return True
    for field in ("provider", "runtime"):
        value = str(entry.get(field) or "").strip().lower()
        if value and (value in _EXACT_CLI_PROVIDERS or any(marker in value for marker in CLI_PROVIDER_MARKERS)):
            return True
    return False


def is_expensive_model(model_id: str) -> bool:
    """判断模型名是否属于已知贵模型/高价档位（便宜档与已选定上位档优先放行）。"""
    low = (model_id or "").strip().lower()
    if not low:
        return False
    if low in SELECTED_MAGPIE_ALLOWLIST:
        return False
    return any(pattern in low for pattern in EXPENSIVE_MODEL_PATTERNS)


def is_cheap_magpie_candidate(entry: Dict[str, Any], *, allow_free_suffix: bool = True) -> bool:
    """是否属于「magpie api + 便宜/免费白名单档」的自动发现候选。"""
    if not isinstance(entry, dict) or is_cli_pool_entry(entry):
        return False
    adapter = str(entry.get("adapter") or "api").strip().lower()
    provider = str(entry.get("provider") or "").strip().lower()
    model = str(entry.get("model") or "").strip().lower()
    if adapter != "api" or provider != "magpie" or not model:
        return False
    if is_banned_model(model) or model in UNAVAILABLE_MAGPIE_MODELS:
        return False
    if model in SELECTED_MAGPIE_ALLOWLIST:
        return True
    if allow_free_suffix and model.endswith("-free") and not is_expensive_model(model):
        return True
    return False


def filter_auto_discovered_entries(
    entries: List[Dict[str, Any]],
    *,
    allow_cli: bool = True,
    exclude_expensive: bool = False,
    allow_non_magpie: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    过滤自动发现结果：默认通用放行全部非禁用模型（含多厂商 API / Ollama / LM Studio / 本地 CLI），
    并始终强制拦截 ``se_contracts.model_pool.BANNED_MODELS``。

    - allow_cli=False：丢弃全部本地 CLI 候选；
    - exclude_expensive=True：丢弃已知贵模型与非便宜白名单档位；
    - allow_non_magpie=False：丢弃 Ollama / LM Studio / 自定义端点等非 magpie 来源。
    """
    kept: List[Dict[str, Any]] = []
    allowlisted: List[Dict[str, Any]] = []
    free_suffix: List[Dict[str, Any]] = []
    dropped = {
        "cli": 0, "non_magpie": 0, "expensive": 0,
        "non_whitelist": 0, "free_suffix_skipped": 0,
        "unavailable": 0, "banned": 0,
    }
    for raw in entries or []:
        if not isinstance(raw, dict):
            continue
        if is_banned_model(raw.get("model")):
            dropped["banned"] += 1
            continue
        if is_cli_pool_entry(raw):
            if allow_cli:
                kept.append(raw)
            else:
                dropped["cli"] += 1
            continue
        adapter = str(raw.get("adapter") or "api").strip().lower()
        provider = str(raw.get("provider") or "").strip().lower()
        model = str(raw.get("model") or "").strip().lower()
        if adapter != "api" or (provider != "magpie" and not allow_non_magpie):
            dropped["non_magpie"] += 1
            continue
        if provider != "magpie":
            # 显式放开非 magpie 来源时（老测试/自定义端点），不套用便宜白名单，只排除贵模型
            if exclude_expensive and is_expensive_model(model):
                dropped["expensive"] += 1
            else:
                kept.append(raw)
            continue
        if not exclude_expensive:
            # 显式关闭贵模型过滤（兼容/调试）：magpie 全部候选放行
            kept.append(raw)
            continue
        if exclude_expensive and is_expensive_model(model):
            dropped["expensive"] += 1
            continue
        if model in UNAVAILABLE_MAGPIE_MODELS:
            dropped["unavailable"] += 1
            continue
        if model in SELECTED_MAGPIE_ALLOWLIST:
            allowlisted.append(raw)
        elif model.endswith("-free"):
            free_suffix.append(raw)
        else:
            dropped["non_whitelist"] += 1
    kept.extend(allowlisted)
    if allowlisted:
        dropped["free_suffix_skipped"] = len(free_suffix)
    else:
        kept.extend(free_suffix)
    return kept, dropped


MODEL_LIBRARY_PRESETS: Dict[str, Dict[str, Any]] = {
    "magpie_free_economy": {
        "id": "magpie_free_economy",
        "name": "方案 A · Magpie 上位替代模型（推荐质量优先）",
        "description": "5 档走本机 Magpie HTTP 网关：producer=qwen3.8-max，reviewer/QA=qwen4-max，创意/架构=glm-5.4/mimo-v2.6-pro，轻量=deepseek-v4.1-flash；无 CLI",
        "slots": {
            "architect": _magpie_spec("auto/glm-5.4"),
            "engineer": _magpie_spec("auto/qwen3.8-max"),
            "creative": _magpie_spec("auto/mimo-v2.6-pro"),
            "vision_qa": _magpie_spec("auto/qwen4-max"),
            "fast_utility": _magpie_spec("auto/deepseek-v4.1-flash"),
        },
    },
    "magpie_free_plus_haiku": {
        "id": "magpie_free_plus_haiku",
        "name": "方案 A+ · 上位替代 + step-5 创意位",
        "description": "生产端 qwen3.8-max，独立 QA/视觉审校 qwen4-max，创意位 step-5，架构位 glm-5.4（仍跨厂商异构，无 CLI）",
        "slots": {
            "architect": _magpie_spec("auto/glm-5.4"),
            "engineer": _magpie_spec("auto/qwen3.8-max"),
            "creative": _magpie_spec("auto/step-5"),
            "vision_qa": _magpie_spec("auto/qwen4-max"),
            "fast_utility": _magpie_spec("auto/deepseek-v4.1-flash"),
        },
    },
    "magpie_fast_demo": {
        "id": "magpie_fast_demo",
        "name": "方案 B · 上位替代 + 轻量便宜档",
        "description": "核心节点 qwen3.8-max/qwen4-max，架构位 glm-5.4，创意位 mimo-v2.6-pro，轻量位 deepseek-v4.1-flash（无 CLI）",
        "slots": {
            "architect": _magpie_spec("auto/glm-5.4"),
            "engineer": _magpie_spec("auto/qwen3.8-max"),
            "creative": _magpie_spec("auto/mimo-v2.6-pro"),
            "vision_qa": _magpie_spec("auto/qwen4-max"),
            "fast_utility": _magpie_spec("auto/deepseek-v4.1-flash"),
        },
    },
}

DEFAULT_PRESET_ID = "magpie_free_economy"


def default_env_for_provider(provider: str) -> str:
    return default_api_key_env_for_provider(provider)


def normalize_slot_spec(spec: Dict[str, Any], *, fallback_base: str = DEFAULT_MAGPIE_API_BASE) -> Dict[str, Any]:
    adapter = str(spec.get("adapter", "api")).strip().lower()
    if adapter not in ("mock", "api", "cli"):
        adapter = "api"
    raw_provider = str(spec.get("provider", "magpie" if adapter == "api" else "mock")).strip().lower()
    if adapter == "api":
        provider = normalize_http_provider(raw_provider)
    else:
        provider = raw_provider
    if adapter == "cli" and provider not in ("agy-cli", "codex-cli", "claude-cli", "gemini-cli"):
        provider = str(spec.get("runtime", "codex-cli")).strip().lower() or "codex-cli"
    # api 模式的 runtime 仅作元数据展示：默认写成 "api"，不再默认成某个本地 CLI 名字。
    runtime_default = provider if adapter == "cli" else ("api" if adapter == "api" else "mock")
    runtime = str(spec.get("runtime", runtime_default)).strip() or runtime_default
    model = str(spec.get("model", "")).strip()
    api_base = str(spec.get("api_base") or "").strip().rstrip("/")
    api_key_env = str(spec.get("api_key_env") or "").strip()
    if adapter == "api":
        provider_norm = normalize_http_provider(provider)
        if provider_norm == "magpie":
            default_base = (os.environ.get("MAGPIE_BASE_URL") or fallback_base or DEFAULT_MAGPIE_API_BASE).strip().rstrip("/")
        else:
            default_base = (default_api_base_for_provider(provider_norm) or "").strip().rstrip("/")
        default_env = default_env_for_provider(provider_norm)
        # 切换 provider 后，前端/旧配置残留的旧 provider 默认 base/env 必须重置为新 provider 默认，
        # 避免把 Magpie 本地地址（或旧 env 名）发给 OpenAI / DeepSeek / Anthropic 等远端端点；
        # 用户自定义的非默认 base/env 原样保留。
        if not api_base or is_foreign_provider_default_base(provider_norm, api_base):
            api_base = default_base
        if not api_key_env or is_foreign_provider_default_env(provider_norm, api_key_env):
            api_key_env = default_env
    else:
        api_key_env = api_key_env or default_env_for_provider(runtime if adapter == "cli" else provider)
    api_key = str(spec.get("api_key") or "").strip()
    return {
        "adapter": adapter,
        "provider": provider or ("codex-cli" if adapter == "cli" else "magpie"),
        "runtime": runtime,
        "model": model,
        "api_base": api_base,
        "api_key_env": api_key_env or default_env_for_provider(provider or "magpie"),
        "api_key": api_key,
    }


def _normalize_exec_model_identity(model: Any) -> str:
    raw = str(model or "").strip().lower()
    if raw.startswith("auto/"):
        raw = raw[5:]
    return raw


def _default_disabled_escalation() -> Dict[str, Dict[str, Any]]:
    return {
        d: {"enabled": False, "rework_threshold": 2, "model": ""}
        for d in ("system", "narrative", "art", "audio")
    }


_SMALL_LOCAL_SIZE_RE = re.compile(
    r"(?:^|[:\-_/])(?:0\.5|1|1\.5|2|3|4|7|8|9|11|12|13|14|20|22|24|27|30|32|34|40|70|72)b(?:$|[:\-_/])",
    re.I,
)


def _is_small_local_model(entry: Dict[str, Any]) -> bool:
    model = str(entry.get("model") or "").strip().lower()
    return bool(_SMALL_LOCAL_SIZE_RE.search(model))


def _rewrite_json_request_body(
    req: urllib.request.Request,
    mutator: Callable[[Dict[str, Any]], None],
) -> urllib.request.Request:
    raw_data = req.data or b"{}"
    payload = json.loads(raw_data.decode("utf-8"))
    if isinstance(payload, dict):
        mutator(payload)
    new_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(
        req.full_url,
        data=new_body,
        headers=dict(req.header_items()),
        method=req.get_method(),
    )


def _mock_execution_spec() -> Dict[str, Any]:
    return {
        "adapter": "mock",
        "provider": "mock",
        "model": "",
        "api_base": "",
        "api_key_env": "OPENAI_API_KEY",
    }


def _total_qa_conflicts_with_roster(
    qa_spec: Optional[Dict[str, Any]],
    producers: List[Dict[str, Any]],
    merge_spec: Dict[str, Any],
) -> bool:
    if not isinstance(qa_spec, dict) or qa_spec.get("adapter") == "mock":
        return False
    qa_model_raw = str(qa_spec.get("model") or "").strip()
    qa_model_norm = _normalize_exec_model_identity(qa_model_raw)
    qa_provider = str(qa_spec.get("provider") or "").strip().lower()
    if not qa_model_norm:
        return False
    merge_provider = str(merge_spec.get("provider") or "").strip().lower()
    merge_model_raw = str(merge_spec.get("model") or "").strip()
    if qa_provider == merge_provider and qa_model_raw == merge_model_raw:
        return True
    for p in producers:
        if p.get("adapter") == "mock":
            continue
        p_provider = str(p.get("provider") or "").strip().lower()
        p_model_norm = _normalize_exec_model_identity(p.get("model"))
        if p_provider == qa_provider and p_model_norm == qa_model_norm:
            return True
    return False


def _to_execution_model_spec(slot_spec: Dict[str, Any]) -> Dict[str, Any]:
    """将统一模型库槽位规格转换为第三层 execution_ai.Model 兼容字典。"""
    slot_spec = normalize_slot_spec(dict(slot_spec))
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
        rt = slot_spec["runtime"] if slot_spec["runtime"] in ("agy-cli", "codex-cli", "claude-cli", "gemini-cli") else "codex-cli"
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
    p_norm = normalize_http_provider(provider)
    exec_provider = (
        p_norm
        if p_norm in ("magpie", "openai", "deepseek", "google", "anthropic", "ollama", "lmstudio", "compatible")
        else "compatible"
    )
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


VISUAL_CRAFT_SLOT_ID = "visual_craft"
VISUAL_CRAFT_AUTO_SLOT_PRIORITY: Tuple[str, ...] = (
    "architect",
    "creative",
    "vision_qa",
    "engineer",
    "fast_utility",
)
_VISUAL_CRAFT_API_PROVIDERS = frozenset({
    "magpie", "openai", "deepseek", "google", "anthropic",
    "compatible", "ollama", "lmstudio",
})
_VISUAL_CRAFT_CLI_PROVIDERS = frozenset({
    "agy-cli", "codex-cli", "claude-cli", "gemini-cli",
})
_VISUAL_CRAFT_POOL_TAG_WEIGHTS: Tuple[Tuple[str, int], ...] = (
    ("architect", 4),
    ("creative", 4),
    ("art", 3),
    ("vision", 2),
    ("review", 1),
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_visual_api_base(api_base: str) -> None:
    if len(api_base) > int(_limits.VISUAL_CRAFT_MAX_API_BASE_CHARS):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft.api_base 长度超过上限。",
            {"field": "visual_craft.api_base"},
        )
    parsed = urlsplit(api_base)
    host = (parsed.hostname or "").lower()
    if (
        not host
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or any(ch.isspace() for ch in api_base)
        or (
            parsed.scheme != "https"
            and not (
                parsed.scheme == "http"
                and host in {"localhost", "127.0.0.1", "::1"}
            )
        )
    ):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft.api_base 非法：必须为 HTTPS，或本机回环 HTTP 且不含凭据/查询串。",
            {"field": "visual_craft.api_base"},
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft.api_base 端口非法。",
            {"field": "visual_craft.api_base"},
        ) from exc


def _normalize_visual_craft_override(raw: Any) -> Optional[Dict[str, Any]]:
    """Validate an optional advanced ``visual_craft`` override; returns None when absent."""
    if raw is None or raw == "" or raw == {}:
        return None
    if not isinstance(raw, dict):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft 覆写必须为 JSON 对象。",
            {"field": "visual_craft"},
        )
    payload = dict(raw)
    model = str(payload.get("model") or "").strip()
    if not model:
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft 必须提供非空 model。",
            {"field": "visual_craft.model"},
        )
    if len(model) > int(_limits.VISUAL_CRAFT_MAX_MODEL_CHARS):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft.model 长度超过上限。",
            {"field": "visual_craft.model"},
        )
    if is_banned_model(model):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            f"visual_craft 使用了被禁用的模型: {model}",
            {"field": "visual_craft.model"},
        )
    adapter = str(payload.get("adapter") or "api").strip().lower()
    if adapter not in ("api", "cli"):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft 仅支持 api 或 cli adapter（禁止 mock/未知值）。",
            {"field": "visual_craft.adapter"},
        )
    raw_key_env = str(payload.get("api_key_env") or "").strip()
    if len(raw_key_env) > int(_limits.VISUAL_CRAFT_MAX_API_KEY_ENV_CHARS):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft.api_key_env 长度超过上限。",
            {"field": "visual_craft.api_key_env"},
        )
    if raw_key_env and not _ENV_NAME_RE.match(raw_key_env):
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft.api_key_env 不是合法环境变量名。",
            {"field": "visual_craft.api_key_env"},
        )
    if adapter == "api":
        provider = normalize_http_provider(payload.get("provider") or "magpie")
        if provider not in _VISUAL_CRAFT_API_PROVIDERS:
            raise PoolModeError(
                "ERR_VISUAL_CRAFT_INVALID",
                f"visual_craft api provider 不在白名单: {provider!r}",
                {"field": "visual_craft.provider"},
            )
        api_base = str(payload.get("api_base") or "").strip().rstrip("/")
        if api_base:
            _validate_visual_api_base(api_base)
        elif provider == "compatible":
            raise PoolModeError(
                "ERR_VISUAL_CRAFT_INVALID",
                "visual_craft 使用 compatible provider 时必须填写 api_base。",
                {"field": "visual_craft.api_base"},
            )
        runtime = "api"
    else:
        runtime = str(payload.get("runtime") or payload.get("provider") or "").strip().lower()
        if runtime not in _VISUAL_CRAFT_CLI_PROVIDERS:
            raise PoolModeError(
                "ERR_VISUAL_CRAFT_INVALID",
                f"visual_craft cli runtime 不在白名单: {runtime!r}",
                {"field": "visual_craft.runtime"},
            )
        provider = runtime
        api_base = ""
    normalized = normalize_slot_spec({
        "adapter": adapter,
        "provider": provider,
        "runtime": runtime,
        "model": model,
        "api_base": api_base,
        "api_key_env": raw_key_env or default_env_for_provider(
            runtime if adapter == "cli" else provider
        ),
        "api_key": str(payload.get("api_key") or "").strip(),
    })
    if normalized.get("adapter") != adapter or normalized.get("model") != model:
        raise PoolModeError(
            "ERR_VISUAL_CRAFT_INVALID",
            "visual_craft 规格规范化后失真，已拒绝。",
            {"field": "visual_craft"},
        )
    return normalized


def _visual_craft_public(normalized: Dict[str, Any]) -> Dict[str, Any]:
    """Secret-free redacted echo of a validated visual_craft spec (never includes api_key)."""
    spec = normalize_slot_spec(dict(normalized or {}))
    env_name = str(spec.get("api_key_env") or "")
    has_api_key = bool(
        str(spec.get("api_key") or "").strip()
        or (env_name and os.environ.get(env_name, "").strip())
        or spec.get("provider") == "magpie"
        or is_loopback_url(str(spec.get("api_base") or ""))
    )
    return {
        "slot": VISUAL_CRAFT_SLOT_ID,
        "adapter": spec.get("adapter") or "",
        "provider": spec.get("provider") or "",
        "runtime": spec.get("runtime") or "",
        "model": spec.get("model") or "",
        "api_base": spec.get("api_base") or "",
        "api_key_env": env_name,
        "has_api_key": has_api_key,
        "redacted": True,
    }


def validate_visual_craft_override(raw: Any) -> Dict[str, Any]:
    """Structured validator/redacted echo for UI/API consumers (never echoes api_key)."""
    try:
        normalized = _normalize_visual_craft_override(raw)
    except PoolModeError as exc:
        return {
            "ok": False,
            "errors": [exc.message],
            "error_code": exc.code,
            "details": exc.details,
            "spec": None,
            "redacted": None,
        }
    if normalized is None:
        return {
            "ok": True,
            "errors": [],
            "error_code": "",
            "details": {},
            "spec": None,
            "redacted": None,
        }
    public = _visual_craft_public(normalized)
    return {
        "ok": True,
        "errors": [],
        "error_code": "",
        "details": {},
        "spec": public,
        "redacted": public,
    }


class ModelLibraryStore:
    """跨三层共享的 5 档模型库持久化与展开控制器（本地持久化，不污染 Git）。"""

    def __init__(self, settings_path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self.settings_path = settings_path
        self.active_preset: str = DEFAULT_PRESET_ID
        self._slots: Dict[str, Dict[str, Any]] = copy.deepcopy(MODEL_LIBRARY_PRESETS[DEFAULT_PRESET_ID]["slots"])
        self._visual_craft: Optional[Dict[str, Any]] = None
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
            if "visual_craft" in saved:
                try:
                    self._visual_craft = _normalize_visual_craft_override(
                        saved.get("visual_craft")
                    )
                except PoolModeError as exc:
                    logger.warning(
                        "Ignoring invalid visual_craft override in %s: %s",
                        self.settings_path, exc,
                    )
                    self._visual_craft = None
        except Exception as exc:
            logger.warning("Failed to load model library settings from %s: %s", self.settings_path, exc)

    def _save(self) -> None:
        if self.settings_path is None:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_preset": self.active_preset,
            "slots": self._slots,
        }
        if self._visual_craft is not None:
            payload["visual_craft"] = self._visual_craft
        atomic_write_json(self.settings_path, payload)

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
            visual_craft_resolved: Optional[Dict[str, Any]] = None
            try:
                resolved_vc = resolve_visual_polish_model(
                    {"slots": copy.deepcopy(self._slots)},
                    visual_craft=copy.deepcopy(self._visual_craft),
                    allow_cli=False,
                )
                if isinstance(resolved_vc, dict):
                    visual_craft_resolved = {
                        k: v for k, v in resolved_vc.items() if k != "api_key"
                    }
            except PoolModeError:
                visual_craft_resolved = None
            return {
                "active_preset": self.active_preset,
                "slots": slots_out,
                "visual_craft": (
                    _visual_craft_public(self._visual_craft)
                    if self._visual_craft is not None
                    else None
                ),
                "visual_craft_resolved": visual_craft_resolved,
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

            if "visual_craft" in payload or payload.get("clear_visual_craft"):
                if payload.get("clear_visual_craft"):
                    self._visual_craft = None
                else:
                    self._visual_craft = _normalize_visual_craft_override(
                        payload.get("visual_craft")
                    )

            self._save()
            return self.get_snapshot()

    def get_visual_craft_override(self) -> Optional[Dict[str, Any]]:
        """Internal copy of the validated override (for routing, never exposed via snapshot)."""
        with self._lock:
            return copy.deepcopy(self._visual_craft)

    def expand_deliberation_agents(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._load()
            out: List[Dict[str, Any]] = []
            for role_key, slot_id in DELIBERATION_ROLE_SLOT_MAP.items():
                spec = normalize_slot_spec(dict(self._slots[slot_id]))
                spec["key"] = role_key
                out.append(spec)
            return out

    def expand_orchestrator_workers(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._load()
            out: List[Dict[str, Any]] = []
            for role_key, slot_id in ORCHESTRATOR_ROLE_SLOT_MAP.items():
                spec = normalize_slot_spec(dict(self._slots[slot_id]))
                spec["key"] = role_key
                out.append(spec)
            return out

    def expand_execution_roster(
        self,
        existing_roster: Optional[Dict[str, Any]] = None,
        *,
        mode: str = "api",
        forbid_mock_fallback: bool = False,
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
            dispatch_spec = _to_execution_model_spec(self._slots[EXECUTION_SPECIAL_ROLE_SLOT["dispatch"]])
            merge_spec = _to_execution_model_spec(self._slots[EXECUTION_SPECIAL_ROLE_SLOT["merge"]])
            if mode == "mock":
                total_qa_spec = _mock_execution_spec()
            else:
                qa_slot = EXECUTION_SPECIAL_ROLE_SLOT.get("total_qa", "architect")
                total_qa_spec = _to_execution_model_spec(self._slots[qa_slot])
                if _total_qa_conflicts_with_roster(total_qa_spec, producers, merge_spec):
                    resolved_qa = None
                    for cand_slot in ("architect", "vision_qa", "engineer", "creative", "fast_utility"):
                        if cand_slot == qa_slot or cand_slot not in self._slots:
                            continue
                        cand_spec = _to_execution_model_spec(self._slots[cand_slot])
                        if not _total_qa_conflicts_with_roster(cand_spec, producers, merge_spec):
                            resolved_qa = cand_spec
                            break
                    if resolved_qa is None:
                        existing_qa = (existing_roster or {}).get("total_qa")
                        if (
                            isinstance(existing_qa, dict)
                            and existing_qa.get("adapter") != "mock"
                            and not _total_qa_conflicts_with_roster(existing_qa, producers, merge_spec)
                        ):
                            resolved_qa = dict(existing_qa)
                        else:
                            resolved_qa = _mock_execution_spec()
                    total_qa_spec = resolved_qa
            if forbid_mock_fallback and mode != "mock":
                mock_roles: List[str] = []
                for prod in producers:
                    if prod.get("adapter") == "mock":
                        mock_roles.append(f"producer:{prod.get('id')}")
                for disc, rev in reviewers.items():
                    if rev.get("adapter") == "mock":
                        mock_roles.append(f"reviewer:{disc}")
                for role_name, spec in (
                    ("dispatch", dispatch_spec),
                    ("merge", merge_spec),
                    ("total_qa", total_qa_spec),
                ):
                    if spec.get("adapter") == "mock":
                        mock_roles.append(role_name)
                if mock_roles:
                    raise PoolModeError(
                        ERR_MOCK_NOT_EXPLICIT,
                        "真实模型模式下禁止静默回退 mock：模型库槽位未配置为可用真实模型"
                        f"（受影响角色：{', '.join(mock_roles)}）。请先在模型中心配置并应用真实模型，"
                        "或显式切换到 mock 模式。",
                        {"roles": mock_roles, "pool_mode": "live", "source": "model_library"},
                    )
            out: Dict[str, Any] = {
                "mode": "mock" if mode == "mock" else "api",
                "producers": producers,
                "reviewers": reviewers,
                "dispatch": dispatch_spec,
                "merge": merge_spec,
                "total_qa": total_qa_spec,
            }
            if mode != "mock" and self._visual_craft is not None:
                out["visual_craft"] = _to_execution_model_spec(self._visual_craft)
            if isinstance((existing_roster or {}).get("escalation"), dict):
                out["escalation"] = copy.deepcopy(existing_roster["escalation"])
            else:
                slot_has_qwen4 = any(
                    s.get("adapter") == "api"
                    and s.get("provider") == "magpie"
                    and normalize_model_bare_name(s.get("model")) == "qwen4-max"
                    for s in self._slots.values()
                )
                all_magpie_producers = bool(producers) and all(
                    p.get("adapter") == "api" and p.get("provider") == "magpie"
                    for p in producers
                )
                if not all_magpie_producers or not slot_has_qwen4:
                    out["escalation"] = _default_disabled_escalation()
            return out


# ---------------------------------------------------------------------------
# 第一层（讨论层）+ 第二层（独立 QA）+ 第三层（执行层）动态模型池与智能能力路由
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
    "cli": "本地CLI",
    "local": "本机运行",
    "image": "图像生成",
    "audio_gen": "音频生成",
}

POOL_STRATEGIES: List[Dict[str, str]] = [
    {
        "id": "free_diverse",
        "name": "多模型智能推荐",
        "desc": "基于本机实测可用模型与 CLI，优先免费/本地通道并按工种专长与跨厂商异构自动推荐",
    },
    {
        "id": "speed_first",
        "name": "极速响应优先",
        "desc": "优先调度低延迟/轻量本地模型，加快策划发牌、评审与执行节奏",
    },
    {
        "id": "cli_first",
        "name": "本地 CLI 优先",
        "desc": "优先把工程、架构与审校任务推荐给本机已安装的 Claude / Codex / Gemini CLI",
    },
    {
        "id": "single_model",
        "name": "单模型全托管",
        "desc": "仅使用 1 个选定主力模型托管全部环节，适合只开了一个本地模型或接口的环境",
    },
]

# 仅保留作兼容/离线参考（默认模型池不再硬编码塞入，完全以本机实时扫描结果为准）
# 参考条目也遵守真实测评约束：magpie api + 便宜档，不含本地 CLI、不含贵模型。
DEFAULT_MODEL_POOL: List[Dict[str, Any]] = [
    {
        "id": "magpie::auto/deepseek-v4.1-flash",
        "label": "DeepSeek V4.1 Flash",
        "adapter": "api",
        "provider": "magpie",
        "runtime": "api",
        "model": "auto/deepseek-v4.1-flash",
        "api_base": DEFAULT_MAGPIE_API_BASE,
        "api_key_env": "MAGPIE_API_KEY",
        "api_key": "",
        "vendor": "deepseek",
        "modality": "chat",
        "tags": ["fast", "architect", "code", "review"],
        "free_priority": True,
        "enabled": True,
        "origin": "manual",
    },
]

# 保留导出符号作兼容；不再用开发期临时渠道名静默隐藏用户网关模型，禁用模型统一由 BANNED_MODELS 管控。
GATEWAY_SKIP_PATTERNS: Tuple[str, ...] = ()

DELIBERATION_ROUTING_ROLES: List[Dict[str, Any]] = [
    {
        "key": "lead_designer",
        "layer": "deliberation",
        "group": "L1 · 统筹与大纲",
        "label": "主策划（定界 / 大纲起草与合稿）",
        "prefer_tags": ["architect", "narrative", "fast"],
        "prefer_cli": True,
        "avoid_same_vendor_as": [],
    },
    {
        "key": "card_pool:0",
        "layer": "deliberation",
        "group": "L1 · 创意发牌池",
        "label": "发牌通道 A（极速发散）",
        "prefer_tags": ["fast", "architect", "narrative"],
        "avoid_same_vendor_as": [],
        "require_fast": True,
    },
    {
        "key": "card_pool:1",
        "layer": "deliberation",
        "group": "L1 · 创意发牌池",
        "label": "发牌通道 B（玩法机制）",
        "prefer_tags": ["fast", "code", "gameplay"],
        "avoid_same_vendor_as": ["card_pool:0"],
        "require_fast": True,
    },
    {
        "key": "card_pool:2",
        "layer": "deliberation",
        "group": "L1 · 创意发牌池",
        "label": "发牌通道 C（风格与反差）",
        "prefer_tags": ["fast", "narrative", "creative", "art"],
        "avoid_same_vendor_as": ["card_pool:0", "card_pool:1"],
        "require_fast": True,
    },
    {
        "key": "feasibility_and_fusion_judge",
        "layer": "deliberation",
        "group": "L1 · 创意发牌池",
        "label": "融合检验与定调判官",
        "prefer_tags": ["code", "review", "fast"],
        "prefer_cli": True,
        "avoid_same_vendor_as": ["lead_designer"],
    },
    {
        "key": "reviewer:commercial_player",
        "layer": "deliberation",
        "group": "L1 · 圆桌评审团",
        "label": "评审 · 玩家体验与留存",
        "prefer_tags": ["review", "creative", "fast"],
        "avoid_same_vendor_as": ["lead_designer"],
    },
    {
        "key": "reviewer:narrative",
        "layer": "deliberation",
        "group": "L1 · 圆桌评审团",
        "label": "评审 · 叙事与人物动机",
        "prefer_tags": ["narrative", "creative"],
        "avoid_same_vendor_as": ["lead_designer", "reviewer:commercial_player"],
    },
    {
        "key": "reviewer:tech",
        "layer": "deliberation",
        "group": "L1 · 圆桌评审团",
        "label": "评审 · 系统与工程可行性",
        "prefer_tags": ["code", "gameplay", "review"],
        "prefer_cli": True,
        "avoid_same_vendor_as": ["lead_designer", "reviewer:commercial_player", "reviewer:narrative"],
    },
    {
        "key": "reviewer:art",
        "layer": "deliberation",
        "group": "L1 · 圆桌评审团",
        "label": "评审 · 美术风格与资产控量",
        "prefer_tags": ["art", "vision", "review"],
        "avoid_same_vendor_as": ["lead_designer", "reviewer:commercial_player", "reviewer:narrative", "reviewer:tech"],
    },
    {
        "key": "conflict_triage",
        "layer": "deliberation",
        "group": "L1 · 圆桌评审团",
        "label": "分歧归类助手",
        "prefer_tags": ["fast", "triage"],
        "avoid_same_vendor_as": [],
        "require_fast": True,
    },
    {
        "key": "specialist:system",
        "layer": "deliberation",
        "group": "L1 · 详细设计展开",
        "label": "详设 · 玩法与系统规则",
        "prefer_tags": ["code", "gameplay"],
        "prefer_cli": True,
        "avoid_same_vendor_as": [],
    },
    {
        "key": "specialist:narrative",
        "layer": "deliberation",
        "group": "L1 · 详细设计展开",
        "label": "详设 · 叙事与场景文案",
        "prefer_tags": ["narrative", "creative"],
        "avoid_same_vendor_as": ["specialist:system"],
    },
    {
        "key": "specialist:art",
        "layer": "deliberation",
        "group": "L1 · 详细设计展开",
        "label": "详设 · 美术规格与视觉",
        "prefer_tags": ["art", "vision"],
        "avoid_same_vendor_as": ["specialist:system"],
    },
    {
        "key": "specialist:audio",
        "layer": "deliberation",
        "group": "L1 · 详细设计展开",
        "label": "详设 · 音频与声景",
        "prefer_tags": ["audio", "fast"],
        "avoid_same_vendor_as": [],
    },
    {
        "key": "post_write_auditor",
        "layer": "deliberation",
        "group": "L1 · 质量体检",
        "label": "独立质量体检员（异构盲测）",
        "prefer_tags": ["review", "vision", "code"],
        "prefer_cli": True,
        "avoid_same_vendor_as": ["lead_designer", "specialist:system", "specialist:narrative"],
    },
]

ORCHESTRATOR_ROUTING_ROLES: List[Dict[str, Any]] = [
    {
        "key": "orch::ROLE_QA_INTEG",
        "role_id": "ROLE_QA_INTEG",
        "layer": "orchestrator",
        "group": "L2 · 编排与独立验收",
        "label": "独立 QA 验收官（场景编写与防放水终验）",
        "prefer_tags": ["review", "vision", "code"],
        "prefer_cli": True,
        "avoid_same_vendor_as": ["exec::producer:system", "exec::producer:narrative", "lead_designer"],
    },
    {
        # v6 模块化 DAG 架构师：编排层角色，负责读策划案后自主拆分模块/小任务/跨模块关联；
        # 与独立 QA 验收官（ROLE_QA_INTEG）分槽位、分模型、可单独热切换。
        "key": "orch::ROLE_DAG_ARCHITECT",
        "role_id": "ROLE_DAG_ARCHITECT",
        "layer": "orchestrator",
        "group": "L2 · 编排与独立验收",
        "label": "DAG 架构师（模块化拆分与跨模块联调编排）",
        "prefer_tags": ["architect", "code", "review"],
        "prefer_cli": False,
        "prefer_api": True,
        "avoid_same_vendor_as": ["lead_designer"],
    },
]

EXECUTION_ROUTING_ROLES: List[Dict[str, Any]] = [
    {
        "key": "exec::producer:system",
        "role_id": "producer:system",
        "discipline": "system",
        "layer": "execution",
        "group": "L3 · 生产执行 Agent",
        "label": "程序执行 Agent（脚手架 / 系统逻辑实现）",
        "prefer_tags": ["code", "gameplay", "architect"],
        "prefer_cli": True,
        "avoid_same_vendor_as": [],
    },
    {
        "key": "exec::producer:narrative",
        "role_id": "producer:narrative",
        "discipline": "narrative",
        "layer": "execution",
        "group": "L3 · 生产执行 Agent",
        "label": "叙事执行 Agent（对白 / 剧情数据生成）",
        "prefer_tags": ["narrative", "creative"],
        "avoid_same_vendor_as": ["exec::producer:system"],
    },
    {
        "key": "exec::producer:art",
        "role_id": "producer:art",
        "discipline": "art",
        "layer": "execution",
        "group": "L3 · 生产执行 Agent",
        "label": "美术执行 Agent（视觉清单 / 资产规格生成）",
        "prefer_tags": ["art", "vision", "creative"],
        "avoid_same_vendor_as": ["exec::producer:system"],
    },
    {
        "key": "exec::producer:audio",
        "role_id": "producer:audio",
        "discipline": "audio",
        "layer": "execution",
        "group": "L3 · 生产执行 Agent",
        "label": "音频执行 Agent（音效 / 声景清单生成）",
        "prefer_tags": ["audio", "fast", "triage"],
        "avoid_same_vendor_as": [],
    },
    {
        "key": "exec::reviewer:system",
        "role_id": "reviewer:system",
        "discipline": "system",
        "layer": "execution",
        "group": "L3 · 工种异构审校 Agent",
        "label": "程序交付审校（与程序执行异构）",
        "prefer_tags": ["review", "code"],
        "prefer_cli": True,
        "avoid_same_vendor_as": ["exec::producer:system"],
    },
    {
        "key": "exec::reviewer:narrative",
        "role_id": "reviewer:narrative",
        "discipline": "narrative",
        "layer": "execution",
        "group": "L3 · 工种异构审校 Agent",
        "label": "叙事交付审校（与叙事执行异构）",
        "prefer_tags": ["review", "narrative"],
        "avoid_same_vendor_as": ["exec::producer:narrative"],
    },
    {
        "key": "exec::reviewer:art",
        "role_id": "reviewer:art",
        "discipline": "art",
        "layer": "execution",
        "group": "L3 · 工种异构审校 Agent",
        "label": "美术交付审校（看图与资产一致性）",
        "prefer_tags": ["vision", "review", "art"],
        "avoid_same_vendor_as": ["exec::producer:art"],
    },
    {
        "key": "exec::reviewer:audio",
        "role_id": "reviewer:audio",
        "discipline": "audio",
        "layer": "execution",
        "group": "L3 · 工种异构审校 Agent",
        "label": "音频交付审校（声景规范抽查）",
        "prefer_tags": ["review", "fast", "audio"],
        "avoid_same_vendor_as": ["exec::producer:audio"],
    },
    {
        "key": "exec::dispatch",
        "role_id": "dispatch",
        "layer": "execution",
        "group": "L3 · 调度与合流 Agent",
        "label": "任务派发调度 Agent",
        "prefer_tags": ["fast", "triage"],
        "avoid_same_vendor_as": [],
        "require_fast": True,
    },
    {
        "key": "exec::merge",
        "role_id": "merge",
        "layer": "execution",
        "group": "L3 · 调度与合流 Agent",
        "label": "产物合流整合 Agent",
        "prefer_tags": ["code", "fast", "review"],
        "prefer_cli": True,
        "avoid_same_vendor_as": [],
    },
    {
        "key": "exec::total_qa",
        "role_id": "total_qa",
        "layer": "execution",
        "group": "L3 · 总合流独立 QA",
        "label": "总合流独立 QA（合流与 QA-FINAL 终验，须与生产/合流异构）",
        "prefer_tags": ["review", "vision", "code"],
        "prefer_cli": False,
        "prefer_api": True,
        "avoid_same_vendor_as": [
            "exec::producer:system",
            "exec::producer:narrative",
            "exec::producer:art",
            "exec::producer:audio",
            "exec::merge",
        ],
    },
]

ALL_LAYER_ROUTING_ROLES: List[Dict[str, Any]] = [
    *DELIBERATION_ROUTING_ROLES,
    *EXECUTION_ROUTING_ROLES,
    *ORCHESTRATOR_ROUTING_ROLES,
]


def infer_model_metadata(
    model_id: str,
    *,
    provider: str = "magpie",
    adapter: str = "api",
    api_base: str = "",
) -> Dict[str, Any]:
    """根据模型名与接入方式（含本地 CLI 与 Ollama/LM Studio）自动推断厂商、模态、能力标签与免费优先标志。"""
    p_low = (provider or "").strip().lower()
    a_low = (adapter or "api").strip().lower()
    if a_low == "cli" or p_low in ("agy-cli", "claude-cli", "codex-cli", "gemini-cli"):
        if p_low == "agy-cli":
            low_m = (model_id or "").strip().lower()
            vend = "anthropic" if "claude" in low_m else "google"
            tags = ["cli", "local"]
            if any(k in low_m for k in ("low", "hydrogen", "medium", "argon")):
                tags.append("fast")
            if any(k in low_m for k in ("neon", "high", "xhigh", "orchestrator", "opus", "sonnet")):
                tags.append("architect")
            if any(k in low_m for k in ("carbon", "neon", "helium", "claude", "orchestrator")):
                tags.extend(["code", "gameplay"])
            if any(k in low_m for k in ("neon", "hydrogen", "claude")):
                tags.extend(["narrative", "creative"])
            if vend == "google":
                tags.extend(["art", "vision"])
            tags.append("review")
            if "low" in low_m or "hydrogen" in low_m:
                tags.extend(["audio", "triage"])
            return {
                "label": f"AGY · {model_id}" if model_id else "Antigravity (agy) CLI",
                "vendor": vend,
                "modality": "chat",
                "tags": list(dict.fromkeys(tags)),
                "free_priority": True,
            }
        cli_map = {
            "claude-cli": ("Claude CLI (本地)", "anthropic", ["cli", "local", "architect", "code", "gameplay", "narrative", "creative", "review"]),
            "codex-cli": ("Codex CLI (本地)", "openai", ["cli", "local", "architect", "code", "gameplay", "review"]),
            "gemini-cli": ("Gemini CLI (本地)", "google", ["cli", "local", "fast", "architect", "creative", "art", "vision", "review"]),
        }
        rt = p_low if p_low in cli_map else "codex-cli"
        lbl, vend, tags = cli_map[rt]
        if model_id and model_id not in ("default", rt):
            lbl = f"{lbl} · {model_id}"
        return {
            "label": lbl,
            "vendor": vend,
            "modality": "chat",
            "tags": list(tags),
            "free_priority": True,
        }

    low = (model_id or "").strip().lower()
    tail = low.split("/")[-1]
    vendor = "custom"
    for v_name, kws in (
        ("stepfun", ("step-", "stepfun")),
        ("deepseek", ("deepseek",)),
        ("minimax", ("minimax",)),
        ("zhipu", ("glm", "chatglm")),
        ("qwen", ("qwen", "qwq")),
        ("xiaomi", ("mimo",)),
        ("moonshot", ("kimi", "moonshot")),
        ("tencent", ("hy4", "hunyuan")),
        ("bytedance", ("doubao", "seedream")),
        ("anthropic", ("claude", "haiku", "sonnet", "opus")),
        ("openai", ("gpt-", "o1", "o3", "o4", "codex")),
        ("google", ("gemini", "gemma")),
        ("meta", ("llama",)),
        ("mistral", ("mistral", "mixtral", "codestral", "devstral")),
        ("microsoft", ("phi-", "phi3", "phi4")),
        ("xai", ("grok",)),
    ):
        if any(k in low for k in kws):
            vendor = v_name
            break

    modality = "chat"
    if any(k in low for k in ("embed", "bge-", "rerank", "mxbai-embed", "nomic-embed", "text-embedding")):
        modality = "embedding"
    elif any(k in low for k in ("seedream", "flux", "dall-e", "gpt-image", "imagen", "midjourney")):
        modality = "image"
    elif any(k in low for k in ("suno", "udio", "tts", "whisper", "eleven", "stable-audio")):
        modality = "audio_gen"

    tags: List[str] = []
    if modality == "embedding":
        tags = ["triage"]
    elif modality == "image":
        tags = ["image", "art"]
    elif modality == "audio_gen":
        tags = ["audio_gen", "audio"]
    else:
        if any(k in tail for k in ("flash", "turbo", "lite", "mini", "haiku", "fast", "step-5", "mimo-v2.6-pro", "glm-5.4", ":7b", ":8b", ":4b", ":3b", "nano")):
            tags.append("fast")
        if any(k in tail for k in ("step-5", "max", "pro", "opus", "sonnet", "gpt-6", "gpt-5", "gpt-4.1", "gemini-4", "gemini-2.5-pro", "r1", ":70b", ":72b", ":32b")):
            tags.append("architect")
        if any(k in tail for k in ("deepseek", "codex", "coder", "codestral", "devstral", "gpt-", "claude", "gemini", "qwen", "qwq", "r1")):
            tags.append("code")
            tags.append("gameplay")
        if any(k in tail for k in ("minimax", "kimi", "step-5", "claude", "doubao", "qwen3", "qwen2.5", "llama")):
            tags.append("narrative")
            tags.append("creative")
        if any(k in tail for k in ("glm", "qwen", "gemini", "gpt-", "step-5", "llava", "vl")):
            tags.append("art")
        if any(k in tail for k in ("glm-5.4", "gemini", "gpt-6", "gpt-5", "gpt-4o", "claude", "qwen3.8-max", "doubao", "llava", "-vl", "vision")):
            tags.append("vision")
        if any(k in tail for k in ("glm", "mimo", "deepseek", "qwen", "claude", "gpt-", "gemini", "r1")):
            tags.append("review")
        if any(k in tail for k in ("flash", "turbo", "lite", "mini", "hy4", ":3b", ":4b", ":7b", ":8b")):
            tags.append("audio")
            tags.append("triage")
        if not tags:
            tags = ["fast", "creative", "review"]
        tags = list(dict.fromkeys(tags))

    is_local_base = bool(api_base) and is_loopback_url(api_base)
    free_priority = (
        low.startswith("auto/")
        or low.endswith("-free")
        or p_low in ("ollama", "lmstudio")
        or is_local_base
    )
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
    model = spec["model"] if spec["adapter"] != "cli" else (spec["model"] or "")
    inferred = infer_model_metadata(
        model or spec["runtime"],
        provider=spec["provider"],
        adapter=spec["adapter"],
        api_base=spec["api_base"],
    )
    default_id = f"cli::{spec['runtime']}" if spec["adapter"] == "cli" and not model else f"{raw.get('source_id') or spec['provider']}::{model or spec['runtime']}"
    entry_id = str(raw.get("id") or default_id).strip()
    tags_raw = raw.get("tags")
    if isinstance(tags_raw, list) and tags_raw:
        tags = [str(t).strip() for t in tags_raw if str(t).strip()]
    else:
        tags = list(inferred["tags"])
    if spec["adapter"] == "cli" and "cli" not in tags:
        tags.insert(0, "cli")
    origin = str(raw.get("origin") or ("discovered" if raw.get("source_kind") else "manual")).strip().lower()
    if origin not in ("discovered", "manual"):
        origin = "manual"
    source_kind = str(raw.get("source_kind") or ("cli" if spec["adapter"] == "cli" else "manual")).strip().lower()
    source_id = str(raw.get("source_id") or (f"cli:{spec['runtime']}" if spec["adapter"] == "cli" else spec["provider"])).strip()
    source_name = str(raw.get("source_name") or ("本地 CLI" if spec["adapter"] == "cli" else ("Magpie 反代网关" if spec["provider"] == "magpie" else "手动添加"))).strip()
    probe_status = str(raw.get("probe_status") or "").strip().lower()
    if probe_status not in ("ok", "fail"):
        probe_status = ""
    raw_lat = raw.get("probe_latency_sec")
    try:
        probe_latency_sec = round(float(raw_lat), 3) if raw_lat is not None and raw_lat != "" else None
    except (TypeError, ValueError):
        probe_latency_sec = None
    return {
        **spec,
        "model": model,
        "id": entry_id,
        "label": str(raw.get("label") or inferred["label"]).strip(),
        "vendor": str(raw.get("vendor") or inferred["vendor"]).strip().lower(),
        "modality": str(raw.get("modality") or inferred["modality"]).strip().lower(),
        "tags": list(dict.fromkeys(tags)),
        "free_priority": bool(raw.get("free_priority", inferred["free_priority"])),
        "enabled": bool(raw.get("enabled", True)),
        "origin": origin,
        "source_id": source_id,
        "source_kind": source_kind,
        "source_name": source_name,
        "available": bool(raw.get("available", True)),
        "cli_path": str(raw.get("cli_path") or ""),
        "probe_status": probe_status,
        "probe_latency_sec": probe_latency_sec,
        "probe_error": str(raw.get("probe_error") or "").strip()[:240],
        "probed_at": str(raw.get("probed_at") or "").strip(),
    }


def probe_pool_model(
    entry: Dict[str, Any],
    *,
    api_timeout_sec: Optional[int] = None,
    cli_timeout_sec: int = 35,
) -> Dict[str, Any]:
    """轻量单模型实时探活（单次请求；仅在 400 参数不兼容时降级重试），供 failover 切换前预检与批量测通复用。"""
    started = time.perf_counter()
    entry_id = str(entry.get("id") or "").strip()
    adapter = str(entry.get("adapter") or "api").strip().lower()
    raw_model = str(entry.get("model") or "").strip()

    if raw_model and is_banned_model(raw_model):
        return {
            "id": entry_id,
            "ok": False,
            "latency_sec": 0.0,
            "error_message": f"模型 {raw_model} 位于禁用黑名单中",
        }

    if adapter == "mock":
        return {
            "id": entry_id,
            "ok": True,
            "latency_sec": 0.0,
            "error_message": "",
        }

    prov_hint = normalize_http_provider(entry.get("provider") or "magpie")
    base_hint = str(entry.get("api_base") or "").strip()
    is_local_non_magpie = prov_hint in ("ollama", "lmstudio") or (
        bool(base_hint) and is_loopback_url(base_hint) and prov_hint != "magpie"
    )
    default_api_to = 45 if is_local_non_magpie else 18
    try:
        api_to = max(3, min(90, int(api_timeout_sec if api_timeout_sec is not None else default_api_to)))
    except (TypeError, ValueError):
        api_to = default_api_to
    try:
        cli_to = max(5, min(120, int(cli_timeout_sec or 35)))
    except (TypeError, ValueError):
        cli_to = 35

    if adapter == "cli":
        rt = str(entry.get("runtime") or entry.get("provider") or "codex-cli").strip().lower()
        if rt not in ("agy-cli", "codex-cli", "claude-cli", "gemini-cli"):
            prov_rt = str(entry.get("provider") or "").strip().lower()
            rt = prov_rt if prov_rt in ("agy-cli", "codex-cli", "claude-cli", "gemini-cli") else "codex-cli"
        if resolve_cli_executable(rt) is None:
            return {
                "id": entry_id,
                "ok": False,
                "latency_sec": round(time.perf_counter() - started, 3),
                "error_message": f"本机未检测到 CLI '{rt}'，请安装或切回其他可用 CLI / API。",
            }
        client = CliLlmClient(
            runtime=rt,
            model=raw_model or "default",
            api_key_env=str(entry.get("api_key_env") or ""),
            api_key=str(entry.get("api_key") or ""),
        )
        res = client.invoke(
            "connection_ping",
            '你是连接测试助手。请严格只返回 JSON 对象：{"ping":"ok"}，不要输出任何其他字符。',
            {"ping": "hello"},
            timeout_sec=cli_to,
        )
        return {
            "id": entry_id,
            "ok": bool(res.ok),
            "latency_sec": round(float(res.runtime_sec or (time.perf_counter() - started)), 3),
            "error_message": "" if res.ok else str(res.error_message or "").strip()[:240],
        }

    # adapter == "api"（支持 OpenAI 兼容 / Magpie / DeepSeek / Google Gemini / Anthropic / Ollama / LM Studio）
    provider = prov_hint
    api_base = base_hint
    api_key_env = str(entry.get("api_key_env") or "").strip() or default_api_key_env_for_provider(provider)
    api_key = resolve_provider_api_key(
        provider,
        api_key=str(entry.get("api_key") or ""),
        api_key_env=api_key_env,
        api_base=api_base,
    )
    if not api_key:
        return {
            "id": entry_id,
            "ok": False,
            "latency_sec": round(time.perf_counter() - started, 3),
            "error_message": f"未配置 API 密钥（环境变量 {api_key_env} 为空）",
        }

    use_max_completion_tokens = False
    include_max_tokens = True
    for rebuild_idx in range(3):
        try:
            req, protocol = build_messages_http_request(
                provider=provider,
                model=raw_model,
                api_key=api_key,
                messages=[{"role": "user", "content": "Reply OK."}],
                api_base=api_base,
                include_response_format=False,
                include_temperature=False,
                max_tokens=16 if include_max_tokens else None,
                stream=False,
            )
            if protocol == "openai_compat" and use_max_completion_tokens and include_max_tokens:
                def _swap_max_tokens(payload: Dict[str, Any]) -> None:
                    if "max_tokens" in payload:
                        payload["max_completion_tokens"] = payload.pop("max_tokens")
                req = _rewrite_json_request_body(req, _swap_max_tokens)
            use_local_sem = is_loopback_url(req.full_url)
            guard = gateway_slot(get_local_gateway_semaphore, api_to) if use_local_sem else nullcontext()
            with guard:
                with open_http_request(req, timeout=api_to) as resp:
                    raw = json.loads(read_body(resp, api_to).decode("utf-8"))
            if isinstance(raw, dict) and raw.get("error"):
                err_obj = raw.get("error")
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                return {
                    "id": entry_id,
                    "ok": False,
                    "latency_sec": round(time.perf_counter() - started, 3),
                    "error_message": str(err_msg or "网关返回错误对象")[:240],
                }
            if not isinstance(raw, dict):
                return {
                    "id": entry_id,
                    "ok": False,
                    "latency_sec": round(time.perf_counter() - started, 3),
                    "error_message": "响应体非合法 JSON 对象",
                }
            if protocol == "google_native" and not raw.get("candidates"):
                return {
                    "id": entry_id,
                    "ok": False,
                    "latency_sec": round(time.perf_counter() - started, 3),
                    "error_message": "响应缺少 candidates 字段",
                }
            if protocol == "anthropic_native" and not raw.get("content"):
                return {
                    "id": entry_id,
                    "ok": False,
                    "latency_sec": round(time.perf_counter() - started, 3),
                    "error_message": "响应缺少 content 字段",
                }
            if protocol == "openai_compat" and not raw.get("choices"):
                return {
                    "id": entry_id,
                    "ok": False,
                    "latency_sec": round(time.perf_counter() - started, 3),
                    "error_message": "响应缺少 choices 字段",
                }
            _ = extract_llm_content(raw, protocol)
            _ = extract_llm_finish_reason(raw, protocol)
            return {
                "id": entry_id,
                "ok": True,
                "latency_sec": round(time.perf_counter() - started, 3),
                "error_message": "",
            }
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:320]
            except Exception:
                pass
            try:
                exc.close()
            except Exception:
                pass
            low = detail.lower()
            if exc.code == 400 and rebuild_idx < 2:
                if "max_completion_tokens" in low and not use_max_completion_tokens and include_max_tokens:
                    use_max_completion_tokens = True
                    continue
                if include_max_tokens and any(k in low for k in ("max_tokens", "max_completion_tokens", "maxoutputtokens")):
                    include_max_tokens = False
                    continue
            return {
                "id": entry_id,
                "ok": False,
                "latency_sec": round(time.perf_counter() - started, 3),
                "error_message": f"HTTP {exc.code}: {detail or exc.reason}"[:240],
            }
        except Exception as exc:
            return {
                "id": entry_id,
                "ok": False,
                "latency_sec": round(time.perf_counter() - started, 3),
                "error_message": str(exc)[:240],
            }
    return {
        "id": entry_id,
        "ok": False,
        "latency_sec": round(time.perf_counter() - started, 3),
        "error_message": "探活参数重建次数耗尽",
    }


def _explain_recommendation(
    m: Dict[str, Any],
    role_meta: Dict[str, Any],
    *,
    avoid_vendors: set[str],
    strategy: str,
) -> str:
    reasons: List[str] = []
    if m.get("adapter") == "cli":
        reasons.append("本机 CLI 直连")
    elif m.get("source_name"):
        sn = str(m["source_name"])
        if "Magpie" in sn:
            sn = "Magpie"
        elif "Ollama" in sn:
            sn = "Ollama"
        elif "LM Studio" in sn:
            sn = "LM Studio"
        reasons.append(sn)
    m_tags = set(m.get("tags") or [])
    matched = [POOL_TAG_LABELS.get(t, t) for t in (role_meta.get("prefer_tags") or []) if t in m_tags][:2]
    if matched:
        reasons.append("擅长" + "/".join(matched))
    if avoid_vendors and m.get("vendor") not in avoid_vendors:
        reasons.append("跨厂商异构")
    elif m.get("free_priority") and strategy == "free_diverse":
        reasons.append("免费/本地优先")
    return " · ".join(reasons) or "本地可用通用模型"


def resolve_all_layer_routing(
    pool: List[Dict[str, Any]],
    *,
    strategy: str = "free_diverse",
    single_model_id: str = "",
    overrides: Optional[Dict[str, str]] = None,
    roles: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    基于本机实时模型池（含本地反代/Ollama/LM Studio 与本地 CLI）为三层所有工作 Agent 推荐并分配最优模型：
    - 零假模型：当池中无任何可用模型时，诚实返回空分配与明确提示，绝不伪造硬编码模型；
    - 为每个 Agent 输出 Top-3 本机可用推荐列表（含推荐理由）+ 实际生效模型；
    - 支持跨厂商异构约束（L1 主策 vs 评审/体检员、L2 独立 QA vs L3 生产工种、L3 执行 vs 验收）。
    """
    ov = overrides or {}
    target_roles = roles if roles is not None else ALL_LAYER_ROUTING_ROLES
    all_enabled_chat = [
        m
        for m in pool
        if m.get("enabled")
        and m.get("available", True)
        and m.get("modality", "chat") == "chat"
        and m.get("adapter") != "mock"
        and not is_banned_model(m.get("model"))
    ]
    failed_enabled_ids = [m["id"] for m in all_enabled_chat if m.get("probe_status") == "fail"]
    healthy_enabled_chat = [m for m in all_enabled_chat if m.get("probe_status") != "fail"]
    chat_enabled = healthy_enabled_chat if healthy_enabled_chat else all_enabled_chat
    if not chat_enabled:
        chat_enabled = [
            m
            for m in pool
            if m.get("available", True)
            and m.get("modality", "chat") == "chat"
            and m.get("adapter") != "mock"
            and not is_banned_model(m.get("model"))
            and m.get("probe_status") != "fail"
        ] or [
            m
            for m in pool
            if m.get("available", True)
            and m.get("modality", "chat") == "chat"
            and m.get("adapter") != "mock"
            and not is_banned_model(m.get("model"))
        ]

    if not chat_enabled:
        empty_rows: List[Dict[str, Any]] = []
        for r_meta in target_roles:
            empty_rows.append(
                {
                    "key": r_meta["key"],
                    "role_id": r_meta.get("role_id", r_meta["key"]),
                    "layer": r_meta.get("layer", "deliberation"),
                    "group": r_meta["group"],
                    "label": r_meta["label"],
                    "model_id": "",
                    "model": "",
                    "model_label": "未检测到可用模型",
                    "adapter": "mock",
                    "provider": "mock",
                    "vendor": "none",
                    "source_name": "",
                    "tags": [],
                    "source": "unassigned",
                    "reason": "未扫描到可用本地模型或 CLI，当前将回退至 Mock 仿真",
                    "recommendations": [],
                }
            )
        diagnostics = {
            "strategy": strategy,
            "enabled_chat_models": 0,
            "enabled_cli_models": 0,
            "enabled_vendors": 0,
            "vendors": [],
            "card_pool_vendors": 0,
            "reviewer_vendors": 0,
            "auditor_heterogeneous": False,
            "qa_heterogeneous": False,
            "image_models": len([m for m in pool if m.get("enabled") and m.get("modality") == "image"]),
            "audio_models": len([m for m in pool if m.get("enabled") and m.get("modality") == "audio_gen"]),
            "has_live_models": False,
            "warnings": [
                "当前未扫描到任何运行中的本地模型网关（Magpie / Ollama / LM Studio）或已安装的本地 CLI。请打开网关后点击「刷新扫描」，或手动添加 API 模型。"
            ],
        }
        return empty_rows, diagnostics

    by_id = {m["id"]: m for m in chat_enabled}
    by_model = {m["model"]: m for m in chat_enabled if m.get("model")}
    # 显式单模型或按 Agent 手工指定时，允许选中池内任意可用对话模型（即使尚未勾选全局启用）
    all_chat_pool = [
        m
        for m in pool
        if m.get("available", True)
        and m.get("modality", "chat") == "chat"
        and m.get("adapter") != "mock"
        and not is_banned_model(m.get("model"))
    ]
    all_by_id = {m["id"]: m for m in all_chat_pool}
    all_by_model = {m["model"]: m for m in all_chat_pool if m.get("model")}

    def _probe_tier(entry: Dict[str, Any]) -> int:
        status = str(entry.get("probe_status") or "").strip().lower()
        if status == "ok":
            return 2
        if status == "fail":
            return 0
        return 1

    single_target: Optional[Dict[str, Any]] = None
    if strategy == "single_model":
        single_target = (
            by_id.get(single_model_id)
            or by_model.get(single_model_id)
            or all_by_id.get(single_model_id)
            or all_by_model.get(single_model_id)
            or max(
                chat_enabled,
                key=lambda m: (
                    _probe_tier(m),
                    1 if m.get("free_priority") else 0,
                    m["id"],
                ),
            )
        )

    chosen_by_role: Dict[str, Dict[str, Any]] = {}
    usage_count: Dict[str, int] = {}
    routing_rows: List[Dict[str, Any]] = []

    def _rank_for_role(role_meta: Dict[str, Any]) -> Tuple[List[Tuple[float, Dict[str, Any]]], set[str]]:
        avoid_vendors = {
            chosen_by_role[k]["vendor"]
            for k in role_meta.get("avoid_same_vendor_as", [])
            if k in chosen_by_role
        }
        prefer_tags = list(role_meta.get("prefer_tags") or [])
        require_fast = bool(role_meta.get("require_fast")) or strategy == "speed_first"
        prefer_cli = bool(role_meta.get("prefer_cli"))
        # v6：DAG 架构师需要长上下文 + 严格 JSON 结构化输出，优先走 API 模型；
        # 其余角色不设 prefer_api，评分与旧版完全一致。
        prefer_api = bool(role_meta.get("prefer_api"))
        high_cap_role = role_meta.get("role_id") in ("total_qa", "ROLE_QA_INTEG", "ROLE_DAG_ARCHITECT") or (
            role_meta.get("key") in (
                "exec::total_qa",
                "orch::ROLE_QA_INTEG",
                "orch::ROLE_DAG_ARCHITECT",
                "lead_designer",
                "post_write_auditor",
            )
        )
        has_larger_model = any(not _is_small_local_model(cand) for cand in chat_enabled)

        scored: List[Tuple[int, float, int, str, Dict[str, Any]]] = []
        for m in chat_enabled:
            score = 0.0
            m_tags = set(m.get("tags") or [])
            is_cli = m.get("adapter") == "cli"
            if strategy == "free_diverse" and m.get("free_priority"):
                score += 6.0
            if strategy == "cli_first":
                score += 14.0 if is_cli else 0.0
            elif prefer_cli and is_cli:
                score += 4.5
            elif prefer_api and not is_cli:
                score += 4.5
            if high_cap_role and has_larger_model and _is_small_local_model(m):
                score -= 22.0
            if require_fast:
                score += 12.0 if "fast" in m_tags else (-6.0 if not is_cli else -3.0)
            elif "fast" in m_tags:
                score += 2.0
            for idx, t in enumerate(prefer_tags):
                if t in m_tags:
                    score += max(2.0, 8.0 - idx * 2.0)
            if m.get("vendor") in avoid_vendors:
                score -= 18.0
            p_tier = _probe_tier(m)
            if p_tier == 2:
                score += 12.0
            elif p_tier == 0:
                score -= 40.0
            score -= usage_count.get(m["id"], 0) * 1.2
            # 实测 ok (2) 永远强优先于未测试 "" (1)，未测试强优先于失败 "fail" (0)
            scored.append((p_tier, score, 1 if m.get("free_priority") else 0, m["id"], m))

        scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
        return [(s[1], s[4]) for s in scored], avoid_vendors

    banned_overrides: List[str] = []
    for r_meta in target_roles:
        role_key = r_meta["key"]
        ranked, avoid_vendors = _rank_for_role(r_meta)
        override_ref = str(ov.get(role_key) or "").strip()
        picked: Optional[Dict[str, Any]] = None
        source = "auto"
        if override_ref:
            if is_banned_model(override_ref.rsplit("::", 1)[-1]):
                banned_overrides.append(f"{role_key}->{override_ref}")
            else:
                hit = (
                    by_id.get(override_ref)
                    or by_model.get(override_ref)
                    or all_by_id.get(override_ref)
                    or all_by_model.get(override_ref)
                )
                if hit is not None:
                    picked = hit
                    source = "manual"
        if picked is None:
            if single_target is not None:
                picked = single_target
                source = "single"
            else:
                picked = ranked[0][1]
                source = "auto"

        chosen_by_role[role_key] = picked
        usage_count[picked["id"]] = usage_count.get(picked["id"], 0) + 1

        recs = [
            {
                "model_id": cand["id"],
                "label": cand["label"],
                "model": cand["model"] or cand["runtime"],
                "adapter": cand["adapter"],
                "provider": cand["provider"],
                "vendor": cand["vendor"],
                "source_name": cand.get("source_name", ""),
                "score": round(sc, 1),
                "reason": _explain_recommendation(cand, r_meta, avoid_vendors=avoid_vendors, strategy=strategy),
            }
            for sc, cand in ranked[:3]
        ]

        routing_rows.append(
            {
                "key": role_key,
                "role_id": r_meta.get("role_id", role_key),
                "layer": r_meta.get("layer", "deliberation"),
                "group": r_meta["group"],
                "label": r_meta["label"],
                "model_id": picked["id"],
                "model": picked["model"] or picked["runtime"],
                "model_label": picked["label"],
                "adapter": picked["adapter"],
                "provider": picked["provider"],
                "vendor": picked["vendor"],
                "source_name": picked.get("source_name", ""),
                "tags": list(picked.get("tags") or []),
                "source": source,
                "reason": _explain_recommendation(picked, r_meta, avoid_vendors=avoid_vendors, strategy=strategy),
                "recommendations": recs,
            }
        )

    enabled_vendors = sorted({m["vendor"] for m in chat_enabled})
    enabled_cli_models = len([m for m in chat_enabled if m.get("adapter") == "cli"])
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
    auditor_hetero = bool(
        "post_write_auditor" in chosen_by_role
        and "lead_designer" in chosen_by_role
        and chosen_by_role["post_write_auditor"]["vendor"] != chosen_by_role["lead_designer"]["vendor"]
    )
    qa_hetero = bool(
        "orch::ROLE_QA_INTEG" in chosen_by_role
        and "exec::producer:system" in chosen_by_role
        and chosen_by_role["orch::ROLE_QA_INTEG"]["vendor"] != chosen_by_role["exec::producer:system"]["vendor"]
    )

    warnings: List[str] = []
    if banned_overrides:
        warnings.append(
            "以下角色手工指定了禁用模型，已自动忽略并改由模型池重新认领："
            + "、".join(banned_overrides)
        )
    if failed_enabled_ids:
        warnings.append(
            f"当前有 {len(failed_enabled_ids)} 个已启用模型最近一次实测失败，自动推荐已优先跳过；建议点击「测通当前列表」并停用失败模型。"
        )
    if not any(m.get("probe_status") in ("ok", "fail") for m in chat_enabled):
        warnings.append("当前启用池尚未做连通性实测；建议在候选模型池点击「⚡ 测通当前列表」确认后再开工。")
    if len(chat_enabled) == 1 or strategy == "single_model":
        warnings.append("当前为单模型模式，创作与审校共用同一模型；启用 2 家以上不同厂商模型/CLI 可自动实现异构审校。")
    elif len(enabled_vendors) < 3:
        warnings.append(f"当前可用模型仅覆盖 {len(enabled_vendors)} 家厂商，建议启用更多本地模型或 CLI 以增强异构评审。")
    if not auditor_hetero and len(enabled_vendors) >= 2 and "post_write_auditor" in chosen_by_role:
        warnings.append("当前质量体检员与主策划落在同一厂商，建议恢复自动推荐或改选异构模型。")

    diagnostics = {
        "strategy": strategy,
        "enabled_chat_models": len(chat_enabled),
        "enabled_cli_models": enabled_cli_models,
        "enabled_vendors": len(enabled_vendors),
        "vendors": enabled_vendors,
        "card_pool_vendors": len(card_pool_vendors),
        "reviewer_vendors": len(reviewer_vendors),
        "auditor_heterogeneous": auditor_hetero,
        "qa_heterogeneous": qa_hetero,
        "image_models": len([m for m in pool if m.get("enabled") and m.get("modality") == "image"]),
        "audio_models": len([m for m in pool if m.get("enabled") and m.get("modality") == "audio_gen"]),
        "has_live_models": True,
        "warnings": warnings,
    }
    return routing_rows, diagnostics


def resolve_deliberation_routing(
    pool: List[Dict[str, Any]],
    *,
    strategy: str = "free_diverse",
    single_model_id: str = "",
    overrides: Optional[Dict[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """兼容接口：返回第一层 15 个角色的动态推荐与路由分配。"""
    return resolve_all_layer_routing(
        pool,
        strategy=strategy,
        single_model_id=single_model_id,
        overrides=overrides,
        roles=DELIBERATION_ROUTING_ROLES,
    )


class ModelPoolStore:
    """
    跨三层动态本地模型池与 Agent 智能推荐器（无固定死池，实时抓取本机网关与 CLI）：
    - 自动探测本机运行中的 Magpie 反代网关、Ollama、LM Studio、自定义 OpenAI 兼容地址及 Claude/Codex/Gemini CLI；
    - 如果未打开 Magpie 等反代服务，绝不会展示或捏造反代模型；
    - 保留用户手动添加的模型（origin='manual'），刷新扫描时仅更新实时探测项（origin='discovered'）；
    - 为 L1（15 Agent）/ L2（独立 QA）/ L3（10 执行与审校 Agent）输出推荐列表并一键热应用到三层。
    """

    def __init__(
        self,
        settings_path: Optional[Path] = None,
        *,
        auto_discover: bool = True,
        allow_cli: bool = True,
        exclude_expensive: bool = False,
        allow_non_magpie: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self.settings_path = settings_path
        self.strategy: str = "free_diverse"
        self.single_model_id: str = ""
        self.overrides: Dict[str, str] = {}
        self.custom_endpoints: List[str] = []
        self.models: List[Dict[str, Any]] = []
        self.last_discovery: Optional[Dict[str, Any]] = None
        self.last_filter: Dict[str, int] = {}
        # 通用产品默认策略：开放本机全部运行网关（Magpie / Ollama / LM Studio / 自定义）与本地 CLI；
        # 仍可通过显式参数或持久化 discovery_filter_prefs 按需收紧成本过滤。
        self.auto_discover_allow_cli: bool = bool(allow_cli)
        self.auto_discover_exclude_expensive: bool = bool(exclude_expensive)
        self.auto_discover_allow_non_magpie: bool = bool(allow_non_magpie)
        self._loaded_from_disk = False
        self._load()
        # The persisted local pool is the operator's source of truth: only run
        # one discovery scan on a truly fresh install (no saved pool file).
        # Existing configs are loaded as-is without re-probing every startup.
        if auto_discover and not self._loaded_from_disk:
            self.refresh_local_models(save=True)

    def _load(self) -> None:
        if self.settings_path is None or not self.settings_path.exists():
            return
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return
            self._loaded_from_disk = True
            if saved.get("strategy") in ("free_diverse", "speed_first", "cli_first", "single_model"):
                self.strategy = saved["strategy"]
            if isinstance(saved.get("single_model_id"), str):
                self.single_model_id = saved["single_model_id"]
            if isinstance(saved.get("overrides"), dict):
                self.overrides = {str(k): str(v) for k, v in saved["overrides"].items() if v}
            if isinstance(saved.get("custom_endpoints"), list):
                self.custom_endpoints = [str(u).strip() for u in saved["custom_endpoints"] if str(u).strip()]
            saved_filter = saved.get("discovery_filter_prefs")
            if isinstance(saved_filter, dict):
                if isinstance(saved_filter.get("allow_cli"), bool):
                    self.auto_discover_allow_cli = saved_filter["allow_cli"]
                if isinstance(saved_filter.get("exclude_expensive"), bool):
                    self.auto_discover_exclude_expensive = saved_filter["exclude_expensive"]
                if isinstance(saved_filter.get("allow_non_magpie"), bool):
                    self.auto_discover_allow_non_magpie = saved_filter["allow_non_magpie"]
            if isinstance(saved.get("models"), list):
                # 兼容旧版本落盘的静态 Magpie 列表：未标注 origin 的 magpie 条目视为 discovered，刷新时按实时探测为准
                loaded: List[Dict[str, Any]] = []
                for m in saved["models"]:
                    if not isinstance(m, dict):
                        continue
                    item = dict(m)
                    if "origin" not in item:
                        item["origin"] = "discovered" if item.get("provider") == "magpie" else "manual"
                    loaded.append(normalize_pool_entry(item))
                self.models = loaded
            saved_discovery = saved.get("last_discovery")
            if isinstance(saved_discovery, dict):
                self.last_discovery = saved_discovery
        except Exception as exc:
            logger.warning("Failed to load model pool settings from %s: %s", self.settings_path, exc)

    @staticmethod
    def _compact_discovery(discovery: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Secret-free lightweight discovery summary persisted with the local pool."""
        if not isinstance(discovery, dict):
            return None
        return {
            "scanned_at": discovery.get("scanned_at") or "",
            "sources": list(discovery.get("sources") or []),
            "clis": list(discovery.get("clis") or []),
            "env_keys": dict(discovery.get("env_keys") or {}),
            "custom_endpoints": list(discovery.get("custom_endpoints") or []),
            "magpie": dict(discovery.get("magpie") or {}),
            "ollama": dict(discovery.get("ollama") or {}),
            "lmstudio": dict(discovery.get("lmstudio") or {}),
        }

    def _save(self) -> None:
        if self.settings_path is None:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "strategy": self.strategy,
            "single_model_id": self.single_model_id,
            "overrides": self.overrides,
            "custom_endpoints": self.custom_endpoints,
            "discovery_filter_prefs": {
                "allow_cli": self.auto_discover_allow_cli,
                "exclude_expensive": self.auto_discover_exclude_expensive,
                "allow_non_magpie": self.auto_discover_allow_non_magpie,
            },
            "models": self.models,
            "last_discovery": self._compact_discovery(self.last_discovery),
        }
        atomic_write_json(self.settings_path, payload)

    def refresh_local_models(
        self,
        *,
        custom_endpoints: Optional[List[str]] = None,
        discovery_override: Optional[Dict[str, Any]] = None,
        save: bool = True,
        allow_cli: Optional[bool] = None,
        exclude_expensive: Optional[bool] = None,
        allow_non_magpie: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """实时重新扫描本机模型网关与 CLI，精确反映当前实际可用的本地模型（未启动的网关不会出现）。"""
        from se_llm.discovery import discover_local_ecosystem

        with self._lock:
            if custom_endpoints is not None:
                self.custom_endpoints = [str(u).strip() for u in custom_endpoints if str(u).strip()]

            eff_allow_cli = self.auto_discover_allow_cli if allow_cli is None else bool(allow_cli)
            eff_exclude_expensive = (
                self.auto_discover_exclude_expensive if exclude_expensive is None else bool(exclude_expensive)
            )
            eff_allow_non_magpie = (
                self.auto_discover_allow_non_magpie if allow_non_magpie is None else bool(allow_non_magpie)
            )

            discovery = (
                discovery_override
                if discovery_override is not None
                # 默认不探测本地 CLI（省启动耗时且避免 CLI 候选进入模型池）；显式 allow_cli=True 才探测
                else discover_local_ecosystem(custom_endpoints=self.custom_endpoints, probe_clis=eff_allow_cli)
            )
            self.last_discovery = discovery

            prev_by_id = {m["id"]: m for m in self.models}
            manual_models = [m for m in self.models if m.get("origin") == "manual"]

            # 默认策略：只自动纳入本机 magpie 便宜/免费白名单档，绝不自动带入本地 CLI 与贵模型
            raw_discovered_all = discovery.get("discovered_models") or []
            raw_discovered, filter_stats = filter_auto_discovered_entries(
                raw_discovered_all,
                allow_cli=eff_allow_cli,
                exclude_expensive=eff_exclude_expensive,
                allow_non_magpie=eff_allow_non_magpie,
            )
            self.last_filter = dict(filter_stats)

            # 统计各网关是否有免费优先路由（如 Magpie auto/*），用于决定默认勾选
            magpie_has_free = any(
                e.get("source_id") == "magpie"
                and (str(e.get("model", "")).lower().startswith("auto/") or str(e.get("model", "")).lower().endswith("-free"))
                for e in raw_discovered
            )

            next_discovered: List[Dict[str, Any]] = []
            seen_ids: set[str] = {m["id"] for m in manual_models}
            magpie_nonfree_enabled = 0
            for raw in raw_discovered:
                if not isinstance(raw, dict):
                    continue
                mid = str(raw.get("model") or "").strip()
                if mid and any(bad in mid.lower() for bad in GATEWAY_SKIP_PATTERNS):
                    continue
                norm = normalize_pool_entry(raw, fallback_base=raw.get("api_base") or DEFAULT_MAGPIE_API_BASE)
                if norm["id"] in seen_ids:
                    continue
                if norm["modality"] == "embedding":
                    norm["enabled"] = False
                elif norm["id"] in prev_by_id:
                    prev = prev_by_id[norm["id"]]
                    norm["enabled"] = bool(prev.get("enabled", True))
                    if prev.get("api_key"):
                        norm["api_key"] = prev["api_key"]
                    for pf in ("probe_status", "probe_latency_sec", "probe_error", "probed_at"):
                        if prev.get(pf) not in (None, ""):
                            norm[pf] = prev[pf]
                elif norm.get("source_id") == "magpie":
                    if magpie_has_free:
                        norm["enabled"] = bool(norm.get("free_priority"))
                    else:
                        norm["enabled"] = magpie_nonfree_enabled < 12
                        if norm["enabled"]:
                            magpie_nonfree_enabled += 1
                elif "enabled" in raw:
                    norm["enabled"] = bool(raw["enabled"])
                else:
                    norm["enabled"] = True
                norm["origin"] = "discovered"
                norm["available"] = True
                seen_ids.add(norm["id"])
                next_discovered.append(norm)

            self.models = [*next_discovered, *manual_models]
            valid_ids = {m["id"] for m in self.models}
            if self.single_model_id and self.single_model_id not in valid_ids:
                first_chat = next((m["id"] for m in self.models if m.get("enabled") and m.get("modality") == "chat"), "")
                self.single_model_id = first_chat
            self.overrides = {k: v for k, v in self.overrides.items() if v in valid_ids}

            if save:
                self._save()
            snap = self._build_snapshot_locked()
            snap["discovered_count"] = len(next_discovered)
            snap["discovery_filter"] = {
                **dict(filter_stats),
                "allow_cli": eff_allow_cli,
                "exclude_expensive": eff_exclude_expensive,
                "allow_non_magpie": eff_allow_non_magpie,
                "raw_count": len(raw_discovered_all),
                "kept_count": len(raw_discovered),
            }
            return snap

    def _build_snapshot_locked(self) -> Dict[str, Any]:
        all_routing, all_diag = resolve_all_layer_routing(
            self.models,
            strategy=self.strategy,
            single_model_id=self.single_model_id,
            overrides=self.overrides,
        )
        delib_routing = [r for r in all_routing if r["layer"] == "deliberation"]
        orch_routing = [r for r in all_routing if r["layer"] == "orchestrator"]
        exec_routing = [r for r in all_routing if r["layer"] == "execution"]

        models_out: List[Dict[str, Any]] = []
        for m in self.models:
            norm_spec = normalize_slot_spec(dict(m))
            m_view = dict(m)
            m_view["provider"] = norm_spec["provider"]
            m_view["api_base"] = norm_spec["api_base"]
            m_view["api_key_env"] = norm_spec["api_key_env"]
            is_local = m["adapter"] == "cli" or (
                m["adapter"] == "api"
                and (
                    m_view["provider"] in ("magpie", "ollama", "lmstudio")
                    or str(m_view["api_base"]).startswith(("http://127.0.0.1", "http://localhost"))
                )
            )
            has_key = bool(
                m.get("api_key")
                or os.environ.get(m_view["api_key_env"], "").strip()
                or (m_view["provider"] == "google" and os.environ.get("GOOGLE_API_KEY", "").strip())
                or is_local
            )
            models_out.append({k: v for k, v in m_view.items() if k != "api_key"} | {"has_api_key": has_key})

        return {
            "strategy": self.strategy,
            "single_model_id": self.single_model_id,
            "overrides": dict(self.overrides),
            "custom_endpoints": list(self.custom_endpoints),
            "strategies": list(POOL_STRATEGIES),
            "tag_labels": dict(POOL_TAG_LABELS),
            "models": models_out,
            "discovery_filter": {
                **dict(self.last_filter),
                "allow_cli": self.auto_discover_allow_cli,
                "exclude_expensive": self.auto_discover_exclude_expensive,
                "allow_non_magpie": self.auto_discover_allow_non_magpie,
            },
            "routing": delib_routing,
            "routing_by_layer": {
                "deliberation": delib_routing,
                "orchestrator": orch_routing,
                "execution": exec_routing,
            },
            "all_routing": all_routing,
            "diagnostics": all_diag,
            "discovery": self.last_discovery,
            "local_env": {
                "clis": (self.last_discovery or {}).get("clis", []),
                "magpie": (self.last_discovery or {}).get("magpie", {}),
                "ollama": (self.last_discovery or {}).get("ollama", {}),
                "lmstudio": (self.last_discovery or {}).get("lmstudio", {}),
                "env_keys": (self.last_discovery or {}).get("env_keys", {}),
                "sources": (self.last_discovery or {}).get("sources", []),
                "scanned_at": (self.last_discovery or {}).get("scanned_at", ""),
            },
        }

    def get_snapshot(self, *, refresh: bool = False) -> Dict[str, Any]:
        with self._lock:
            if not self._loaded_from_disk and self.settings_path and self.settings_path.exists():
                self._load()
            if refresh:
                return self.refresh_local_models(save=False)
            return self._build_snapshot_locked()

    def update(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if payload.get("reset_default"):
                self.strategy = "free_diverse"
                self.single_model_id = ""
                self.overrides = {}
                self.models = [m for m in self.models if m.get("origin") == "manual"]
                self.refresh_local_models(save=True)
                return self.get_snapshot(refresh=False)
            if payload.get("strategy") in ("free_diverse", "speed_first", "cli_first", "single_model"):
                self.strategy = str(payload["strategy"])
            if isinstance(payload.get("single_model_id"), str):
                self.single_model_id = payload["single_model_id"].strip()
            if isinstance(payload.get("overrides"), dict):
                self.overrides = {str(k): str(v).strip() for k, v in payload["overrides"].items() if str(v).strip()}
            if isinstance(payload.get("custom_endpoints"), list):
                self.custom_endpoints = [str(u).strip() for u in payload["custom_endpoints"] if str(u).strip()]
            if isinstance(payload.get("models"), list):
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
                self.models = next_models
            self._save()
            return self.get_snapshot(refresh=False)

    def probe_enabled_models(
        self,
        *,
        only_unprobed: bool = False,
        include_failed: bool = True,
        model_ids: Optional[List[str]] = None,
        disable_failed: bool = False,
        api_timeout_sec: Optional[int] = None,
        cli_timeout_sec: int = 35,
        probe_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """并发批量预检池内已启用对话模型，并持久化 probe_status / latency / error。"""
        id_filter = {str(x).strip() for x in (model_ids or []) if str(x).strip()} or None
        with self._lock:
            targets: List[Dict[str, Any]] = []
            for m in self.models:
                if (m.get("modality") or "chat") != "chat" or m.get("adapter") == "mock":
                    continue
                if is_banned_model(m.get("model")):
                    continue
                if id_filter is not None:
                    if m.get("id") not in id_filter:
                        continue
                elif not m.get("enabled"):
                    continue
                status = str(m.get("probe_status") or "").strip().lower()
                if only_unprobed and status != "":
                    continue
                if not include_failed and status == "fail":
                    continue
                targets.append(dict(m))

        def _run_one(entry: Dict[str, Any]) -> Dict[str, Any]:
            eid = str(entry.get("id") or "")
            try:
                raw = (
                    probe_fn(entry)
                    if probe_fn is not None
                    else probe_pool_model(
                        entry,
                        api_timeout_sec=api_timeout_sec,
                        cli_timeout_sec=cli_timeout_sec,
                    )
                ) or {}
            except Exception as exc:
                return {
                    "id": eid,
                    "ok": False,
                    "latency_sec": 0.0,
                    "error_message": str(exc)[:240],
                }
            ok = bool(raw.get("ok"))
            try:
                lat = round(float(raw.get("latency_sec") or 0.0), 3)
            except (TypeError, ValueError):
                lat = 0.0
            return {
                "id": eid,
                "ok": ok,
                "latency_sec": lat,
                "error_message": "" if ok else str(raw.get("error_message") or "").strip()[:240],
            }

        results: List[Dict[str, Any]] = []
        if targets:
            with ThreadPoolExecutor(max_workers=min(6, len(targets))) as ex:
                results = list(ex.map(_run_one, targets))

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        by_id = {r["id"]: r for r in results}
        ok_cnt = 0
        fail_cnt = 0
        disabled_cnt = 0
        with self._lock:
            for m in self.models:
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
            self._save()
            snap = self._build_snapshot_locked()
        snap["probe_summary"] = {
            "probed": len(results),
            "ok": ok_cnt,
            "fail": fail_cnt,
            "disabled": disabled_cnt,
            "only_unprobed": bool(only_unprobed),
            "include_failed": bool(include_failed),
            "probed_at": now_iso,
            "results": results,
        }
        return snap

    def failover_failed_model(
        self,
        *,
        failed_model: str = "",
        failed_model_id: str = "",
        role_key: str = "",
        error_message: str = "",
        verify_probe: bool = True,
        max_probe_tries: int = 5,
        api_timeout_sec: Optional[int] = None,
        cli_timeout_sec: int = 35,
        probe_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """将运行期失败的模型标记为 fail，清除指向它的覆盖项，并在分配前对未实测候选做探活验证。"""
        try:
            max_tries = max(1, min(12, int(max_probe_tries)))
        except (TypeError, ValueError):
            max_tries = 5

        target_id = str(failed_model_id or "").strip()
        target_model = str(failed_model or "").strip()
        norm_role = str(role_key or "").strip()

        with self._lock:
            matched: Optional[Dict[str, Any]] = None
            for m in self.models:
                mid = str(m.get("id") or "")
                mname = str(m.get("model") or "")
                if (target_id and mid == target_id) or (target_model and (mname == target_model or mid.endswith(f"::{target_model}"))):
                    matched = m
                    break

            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if matched is not None:
                matched["probe_status"] = "fail"
                matched["probe_error"] = str(error_message or "运行期调用失败，已自动切至池内下一个健康模型")[:240]
                matched["probed_at"] = now_iso
                failed_id = str(matched.get("id") or "")
                failed_name = str(matched.get("model") or target_model)
                # 清除强制指向这个已失效模型的手动覆盖，否则路由无法切换
                for k in list(self.overrides.keys()):
                    if self.overrides.get(k) in (failed_id, failed_name):
                        del self.overrides[k]
                if self.single_model_id in (failed_id, failed_name):
                    self.single_model_id = ""
            else:
                failed_id = target_id
                failed_name = target_model
            self._save()

        probed_attempts: List[Dict[str, Any]] = []
        tried_ids: set[str] = {failed_id} if failed_id else set()
        switched = False
        verified_by_probe = False
        new_model_id = ""
        new_src: Optional[Dict[str, Any]] = None
        new_probe_status = ""

        for _attempt in range(max_tries):
            cand_copy: Optional[Dict[str, Any]] = None
            cand_id = ""
            with self._lock:
                routing, _diag = resolve_all_layer_routing(
                    self.models,
                    strategy=self.strategy,
                    single_model_id=self.single_model_id,
                    overrides=self.overrides,
                )
                by_id = {m["id"]: m for m in self.models}
                new_row = None
                if norm_role:
                    for row in routing:
                        if (
                            row.get("key") == norm_role
                            or row.get("role_id") == norm_role
                            or f"{row.get('layer')}::{row.get('role_id')}" == norm_role
                        ):
                            new_row = row
                            break
                if new_row is None:
                    # 若未指定 role_key，找任意一个未试过的执行层角色作为代表
                    new_row = next(
                        (
                            r
                            for r in routing
                            if r.get("layer") == "execution"
                            and r.get("model_id")
                            and r.get("model_id") not in tried_ids
                        ),
                        None,
                    )

                cand_id = str((new_row or {}).get("model_id") or "")
                cand_src = by_id.get(cand_id) if cand_id else None
                if (
                    cand_src is None
                    or not cand_id
                    or cand_id == failed_id
                    or cand_id in tried_ids
                    or cand_src.get("adapter") == "mock"
                    or cand_src.get("probe_status") == "fail"
                ):
                    break

                cand_status = str(cand_src.get("probe_status") or "").strip().lower()
                if verify_probe and cand_status != "ok":
                    # 释放 self._lock 后再执行网络/CLI 探活，避免长时间阻塞读写
                    cand_copy = dict(cand_src)
                else:
                    new_model_id = cand_id
                    new_src = dict(cand_src)
                    new_probe_status = cand_status
                    verified_by_probe = False
                    switched = True
                    self._save()
                    break

            assert cand_copy is not None
            try:
                raw_probe = (
                    probe_fn(cand_copy)
                    if probe_fn is not None
                    else probe_pool_model(
                        cand_copy,
                        api_timeout_sec=api_timeout_sec,
                        cli_timeout_sec=cli_timeout_sec,
                    )
                ) or {}
            except Exception as exc:
                raw_probe = {
                    "id": cand_id,
                    "ok": False,
                    "latency_sec": 0.0,
                    "error_message": str(exc)[:240],
                }
            probe_ok = bool(raw_probe.get("ok"))
            try:
                probe_lat = round(float(raw_probe.get("latency_sec") or 0.0), 3)
            except (TypeError, ValueError):
                probe_lat = 0.0
            probe_err = str(raw_probe.get("error_message") or "").strip()[:240]
            probe_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            with self._lock:
                tried_ids.add(cand_id)
                cand_live = next((m for m in self.models if m.get("id") == cand_id), None)
                probed_attempts.append(
                    {
                        "id": cand_id,
                        "model": str((cand_live or cand_copy).get("model") or ""),
                        "ok": probe_ok,
                        "latency_sec": probe_lat,
                        "error_message": "" if probe_ok else probe_err,
                    }
                )
                if cand_live is not None:
                    cand_live["probe_latency_sec"] = probe_lat
                    cand_live["probed_at"] = probe_ts
                    if probe_ok:
                        cand_live["probe_status"] = "ok"
                        cand_live["probe_error"] = ""
                    else:
                        cand_live["probe_status"] = "fail"
                        cand_live["probe_error"] = probe_err or "failover 预检失败"
                self._save()
                if probe_ok:
                    new_model_id = cand_id
                    new_src = dict(cand_live or cand_copy)
                    new_probe_status = "ok"
                    verified_by_probe = True
                    switched = True
                    break

        return {
            "switched": switched,
            "failed_model_id": failed_id,
            "failed_model": failed_name,
            "role_key": norm_role,
            "new_model_id": new_model_id if switched else "",
            "new_model": str((new_src or {}).get("model") or "") if switched else "",
            "new_provider": str((new_src or {}).get("provider") or "") if switched else "",
            "new_adapter": str((new_src or {}).get("adapter") or "") if switched else "",
            "verified_by_probe": verified_by_probe,
            "new_probe_status": new_probe_status if switched else "",
            "probed_attempts": probed_attempts,
        }

    def sync_from_gateway(self, gateway_models: List[str], *, api_base: str = DEFAULT_MAGPIE_API_BASE) -> Dict[str, Any]:
        """兼容接口：触发实时全量本地模型扫描并返回最新模型池。"""
        return self.refresh_local_models(save=True)

    def _entry_to_agent_spec(self, src: Optional[Dict[str, Any]], key: str) -> Dict[str, Any]:
        if src is None:
            return {
                "key": key,
                "adapter": "mock",
                "provider": "mock",
                "runtime": "mock",
                "model": "",
                "api_base": "",
                "api_key_env": "OPENAI_API_KEY",
                "api_key": "",
            }
        src = normalize_slot_spec(dict(src))
        return {
            "key": key,
            "adapter": src["adapter"],
            "provider": src["provider"],
            "runtime": src["runtime"],
            "model": src["model"],
            "api_base": src["api_base"],
            "api_key_env": src["api_key_env"],
            "api_key": src.get("api_key", ""),
        }

    def has_enabled_live_models(self) -> bool:
        with self._lock:
            return any(
                m.get("enabled")
                and m.get("available", True)
                and m.get("modality", "chat") == "chat"
                and m.get("adapter") != "mock"
                and not is_banned_model(m.get("model"))
                for m in self.models
            )

    def export_role_claims(self) -> Dict[str, Any]:
        """统一视图：由当前模型池按能力与异构约束向三层角色派发认领结果。"""
        with self._lock:
            routing, diagnostics = resolve_all_layer_routing(
                self.models,
                strategy=self.strategy,
                single_model_id=self.single_model_id,
                overrides=self.overrides,
            )
            by_id = {m["id"]: m for m in self.models}
            by_layer: Dict[str, Dict[str, Dict[str, Any]]] = {
                "deliberation": {},
                "orchestrator": {},
                "execution": {},
            }
            for row in routing:
                layer = str(row.get("layer") or "deliberation")
                model_id = row.get("model_id", "")
                src = by_id.get(model_id) if model_id else None
                if isinstance(src, dict):
                    src = normalize_slot_spec(dict(src))
                adapter = row.get("adapter", "mock")
                by_layer.setdefault(layer, {})[str(row["key"])] = {
                    "role_id": row.get("role_id", row["key"]),
                    "model_id": model_id,
                    "model": row.get("model", ""),
                    "adapter": adapter,
                    "provider": row.get("provider", "mock"),
                    "runtime": str(src.get("runtime") or "") if src else ("mock" if adapter == "mock" else ""),
                    "api_base": str(src.get("api_base") or "") if src else "",
                    "api_key_env": str(src.get("api_key_env") or "") if src else "",
                    "vendor": row.get("vendor", "none"),
                    "source": row.get("source", "auto"),
                    "reason": row.get("reason", ""),
                }
            return {
                "strategy": self.strategy,
                "single_model_id": self.single_model_id,
                "banned_models": sorted(BANNED_MODELS),
                "claims": by_layer,
                "diagnostics": diagnostics,
            }

    def expand_deliberation_agents(self) -> List[Dict[str, Any]]:
        with self._lock:
            routing, _ = resolve_all_layer_routing(
                self.models,
                strategy=self.strategy,
                single_model_id=self.single_model_id,
                overrides=self.overrides,
            )
            by_id = {m["id"]: m for m in self.models}
            out: List[Dict[str, Any]] = []
            for row in routing:
                if row["layer"] != "deliberation":
                    continue
                src = by_id.get(row["model_id"]) if row.get("model_id") else None
                out.append(self._entry_to_agent_spec(src, row["key"]))
            return out

    def expand_orchestrator_workers(self) -> List[Dict[str, Any]]:
        with self._lock:
            routing, _ = resolve_all_layer_routing(
                self.models,
                strategy=self.strategy,
                single_model_id=self.single_model_id,
                overrides=self.overrides,
            )
            by_id = {m["id"]: m for m in self.models}
            row_map = {r["role_id"]: r for r in routing if r["layer"] in ("orchestrator", "execution")}
            qa_row = row_map.get("ROLE_QA_INTEG")
            qa_src = by_id.get(qa_row["model_id"]) if qa_row and qa_row.get("model_id") else None
            arch_row = row_map.get("ROLE_DAG_ARCHITECT")
            arch_src = by_id.get(arch_row["model_id"]) if arch_row and arch_row.get("model_id") else None
            return [
                self._entry_to_agent_spec(qa_src, "ROLE_QA_INTEG"),
                self._entry_to_agent_spec(arch_src, "ROLE_DAG_ARCHITECT"),
            ]

    def expand_execution_roster(
        self,
        existing_roster: Optional[Dict[str, Any]] = None,
        *,
        mode: Optional[str] = None,
        forbid_mock_fallback: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            routing, diag = resolve_all_layer_routing(
                self.models,
                strategy=self.strategy,
                single_model_id=self.single_model_id,
                overrides=self.overrides,
            )
            by_id = {m["id"]: m for m in self.models}
            exec_rows = {r["role_id"]: r for r in routing if r["layer"] == "execution"}
            resolved_mode = mode if mode in ("mock", "api") else ("api" if diag.get("has_live_models") else "mock")

            def _spec_for(role_id: str) -> Dict[str, Any]:
                row = exec_rows.get(role_id)
                src = by_id.get(row["model_id"]) if row and row.get("model_id") else None
                if src is None or resolved_mode == "mock":
                    return {
                        "adapter": "mock",
                        "provider": "mock",
                        "model": "",
                        "api_base": "",
                        "api_key_env": "OPENAI_API_KEY",
                    }
                return _to_execution_model_spec(src)

            producers_in = (existing_roster or {}).get("producers")
            if not isinstance(producers_in, list) or len(producers_in) < 4:
                producers_in = [{"id": d, "discipline": d} for d in ("system", "narrative", "art", "audio")]
            producers: List[Dict[str, Any]] = []
            for p in producers_in:
                disc = str(p.get("discipline", "system"))
                spec = _spec_for(f"producer:{disc}")
                producers.append({"id": str(p.get("id", disc)), "discipline": disc, **spec})
            reviewers = {disc: _spec_for(f"reviewer:{disc}") for disc in ("system", "narrative", "art", "audio")}
            dispatch_spec = _spec_for("dispatch")
            merge_spec = _spec_for("merge")
            total_qa_spec = _spec_for("total_qa")
            if resolved_mode != "mock" and _total_qa_conflicts_with_roster(total_qa_spec, producers, merge_spec):
                resolved_qa: Optional[Dict[str, Any]] = None
                chat_cands = [
                    m
                    for m in self.models
                    if m.get("enabled")
                    and m.get("available", True)
                    and m.get("modality", "chat") == "chat"
                    and m.get("adapter") != "mock"
                ]
                chat_cands.sort(
                    key=lambda m: (
                        1 if "review" in (m.get("tags") or []) else 0,
                        1 if "vision" in (m.get("tags") or []) else 0,
                        1 if m.get("adapter") == "api" else 0,
                        m.get("id", ""),
                    ),
                    reverse=True,
                )
                for cand in chat_cands:
                    cand_spec = _to_execution_model_spec(cand)
                    if not _total_qa_conflicts_with_roster(cand_spec, producers, merge_spec):
                        resolved_qa = cand_spec
                        break
                if resolved_qa is None:
                    existing_qa = (existing_roster or {}).get("total_qa")
                    if (
                        isinstance(existing_qa, dict)
                        and existing_qa.get("adapter") != "mock"
                        and not _total_qa_conflicts_with_roster(existing_qa, producers, merge_spec)
                    ):
                        resolved_qa = dict(existing_qa)
                    else:
                        resolved_qa = _mock_execution_spec()
                total_qa_spec = resolved_qa
            if forbid_mock_fallback and resolved_mode != "mock":
                mock_roles: List[str] = []
                for prod in producers:
                    if prod.get("adapter") == "mock":
                        mock_roles.append(f"producer:{prod.get('id')}")
                for disc, rev in reviewers.items():
                    if rev.get("adapter") == "mock":
                        mock_roles.append(f"reviewer:{disc}")
                for role_name, spec in (
                    ("dispatch", dispatch_spec),
                    ("merge", merge_spec),
                    ("total_qa", total_qa_spec),
                ):
                    if spec.get("adapter") == "mock":
                        mock_roles.append(role_name)
                if mock_roles:
                    raise PoolModeError(
                        ERR_MOCK_NOT_EXPLICIT,
                        "真实模型模式下禁止静默回退 mock：模型池未找到可用的真实模型"
                        f"（受影响角色：{', '.join(mock_roles)}）。请先在模型中心测通并启用真实模型，"
                        "或显式切换到 mock 模式。",
                        {"roles": mock_roles, "pool_mode": "live", "source": "model_pool"},
                    )
            out: Dict[str, Any] = {
                "mode": resolved_mode,
                "producers": producers,
                "reviewers": reviewers,
                "dispatch": dispatch_spec,
                "merge": merge_spec,
                "total_qa": total_qa_spec,
            }
            if isinstance((existing_roster or {}).get("escalation"), dict):
                out["escalation"] = copy.deepcopy(existing_roster["escalation"])
            else:
                pool_has_qwen4 = any(
                    m.get("enabled")
                    and m.get("available", True)
                    and m.get("probe_status") != "fail"
                    and m.get("adapter") == "api"
                    and m.get("provider") == "magpie"
                    and normalize_model_bare_name(m.get("model")) == "qwen4-max"
                    for m in self.models
                )
                all_magpie_producers = bool(producers) and all(
                    p.get("adapter") == "api" and p.get("provider") == "magpie"
                    for p in producers
                )
                if not all_magpie_producers or not pool_has_qwen4:
                    out["escalation"] = _default_disabled_escalation()
            return out

    def pick_vision_capable_fallback(
        self,
        *,
        exclude_models: Tuple[str, ...] | List[str] = (),
        exclude_families: Tuple[str, ...] | List[str] = (),
        preferred_providers: Tuple[str, ...] | List[str] = (),
        probe_unverified: bool = False,
        probe_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        timeout_sec: float = 15.0,
    ) -> Optional[Dict[str, Any]]:
        """从模型池挑选可用且支持视觉（或待探测）的异构备用模型，保持 5 档简洁模型库不变。"""
        with self._lock:
            snapshot_models = [dict(m) for m in self.models]
        return pick_vision_capable_fallback(
            snapshot_models,
            exclude_models=exclude_models,
            exclude_families=exclude_families,
            preferred_providers=preferred_providers,
            probe_unverified=probe_unverified,
            probe_fn=probe_fn,
            timeout_sec=timeout_sec,
        )


def _vision_model_family(model_name: Any) -> str:
    bare = normalize_model_bare_name(model_name)
    if not bare:
        return ""
    for sep in ("-", "_", ".", "/"):
        if sep in bare:
            return bare.split(sep, 1)[0]
    return bare


def get_pool_entry_vision_status(entry: Dict[str, Any]) -> Optional[bool]:
    """Read cached runtime vision capability first, falling back to persisted entry metadata."""
    if not isinstance(entry, dict):
        return None
    if is_cli_pool_entry(entry) or str(entry.get("adapter") or "").strip().lower() == "mock":
        return False
    provider = normalize_http_provider(entry.get("provider") or "magpie")
    api_base = str(entry.get("api_base") or "").strip().rstrip("/") or (
        default_api_base_for_provider(provider) or ""
    )
    model = str(entry.get("model") or "").strip()
    cached = get_cached_vision_capability(provider, api_base, model)
    if cached is not None:
        return cached
    if isinstance(entry.get("vision_supported"), bool):
        return bool(entry["vision_supported"])
    return None


def pick_vision_capable_fallback(
    pool_models: List[Dict[str, Any]] | Tuple[Dict[str, Any], ...],
    *,
    exclude_models: Tuple[str, ...] | List[str] = (),
    exclude_families: Tuple[str, ...] | List[str] = (),
    preferred_providers: Tuple[str, ...] | List[str] = (),
    probe_unverified: bool = False,
    probe_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    timeout_sec: float = 15.0,
) -> Optional[Dict[str, Any]]:
    """Select a healthy heterogeneous vision-capable fallback from ``pool_models``.

    Skips mock/CLI/banned/disabled entries and any endpoint already cached as
    ``no_vision=True``. Prefers ``vision_supported=True`` + heterogeneous family first,
    then unprobed healthy API models (optionally running a 1x1 PNG probe when
    ``probe_unverified=True``).
    """
    excluded_exact = {str(x).strip().lower() for x in (exclude_models or ()) if str(x).strip()}
    excluded_bare = {normalize_model_bare_name(x) for x in (exclude_models or ()) if str(x).strip()}
    excluded_fam = {_vision_model_family(x) for x in (exclude_families or ()) if str(x).strip()}
    pref_provs = {normalize_http_provider(p) for p in (preferred_providers or ()) if str(p).strip()}

    scored: List[Tuple[int, int, int, int, Dict[str, Any], Optional[bool]]] = []
    for raw in pool_models or ():
        if not isinstance(raw, dict):
            continue
        if raw.get("enabled") is False or raw.get("available") is False:
            continue
        if str(raw.get("modality") or "chat").strip().lower() != "chat":
            continue
        adapter = str(raw.get("adapter") or "api").strip().lower()
        if adapter != "api" or is_cli_pool_entry(raw):
            continue
        model = str(raw.get("model") or "").strip()
        if not model or is_banned_model(model):
            continue
        if str(raw.get("probe_status") or "").strip().lower() == "fail":
            continue
        bare = normalize_model_bare_name(model)
        if model.lower() in excluded_exact or bare in excluded_bare:
            continue
        vis_status = get_pool_entry_vision_status(raw)
        if vis_status is False:
            continue
        fam = _vision_model_family(model)
        is_hetero = 0 if (not excluded_fam or fam not in excluded_fam) else 1
        vis_rank = 0 if vis_status is True else 1
        prov_rank = 0 if (not pref_provs or normalize_http_provider(raw.get("provider")) in pref_provs) else 1
        health_rank = 0 if str(raw.get("probe_status") or "").strip().lower() == "ok" else 1
        scored.append((vis_rank, is_hetero, health_rank, prov_rank, dict(raw), vis_status))

    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3], str(item[4].get("model") or "")))
    for _vr, _hr, _ok, _pr, cand, vis_status in scored:
        if vis_status is True or not probe_unverified:
            return cand
        probe_res = (
            probe_fn(cand)
            if probe_fn is not None
            else probe_vision_capability(cand, timeout_sec=timeout_sec)
        ) or {}
        if probe_res.get("vision_supported") is True or probe_res.get("ok") is True:
            cand["vision_supported"] = True
            return cand
    return None


def _visual_pool_mode(obj: Any, explicit: Optional[str]) -> str:
    if explicit is not None:
        return "mock" if str(explicit).strip().lower() in ("mock", "test") else "live"
    raw = None
    if isinstance(obj, Mapping):
        raw = obj.get("pool_mode") if obj.get("pool_mode") is not None else obj.get("mode")
    elif obj is not None:
        raw = getattr(obj, "pool_mode", None) or getattr(obj, "mode", None)
    return "mock" if str(raw or "").strip().lower() == "mock" else "live"


def _visual_polish_spec_routable(
    normalized: Dict[str, Any], *, pool_mode: str, allow_cli: bool
) -> bool:
    model = str(normalized.get("model") or "").strip()
    if not model or is_banned_model(model):
        return False
    adapter = str(normalized.get("adapter") or "api").strip().lower()
    provider = str(normalized.get("provider") or "").strip().lower()
    if adapter == "mock":
        return pool_mode == "mock"
    if adapter == "cli":
        return bool(allow_cli and provider in _VISUAL_CRAFT_CLI_PROVIDERS)
    if adapter == "api":
        if provider not in _VISUAL_CRAFT_API_PROVIDERS:
            return False
        if provider == "compatible" and not str(normalized.get("api_base") or "").strip():
            return False
        return True
    return False


def _spec_dict(spec: Any) -> Dict[str, Any]:
    if isinstance(spec, dict):
        return dict(spec)
    dump = getattr(spec, "model_dump", None)
    if callable(dump):
        try:
            data = dump(mode="json")
            return data if isinstance(data, dict) else {}
        except TypeError:
            try:
                data = dump()
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        except Exception:
            return {}
    return {}


def _roster_visual_candidates(obj: Any) -> List[Tuple[str, Dict[str, Any]]]:
    """Extract high-aesthetic role candidates from a Roster-like object or dict."""
    if isinstance(obj, Mapping):
        producers = obj.get("producers") if isinstance(obj.get("producers"), list) else []
        reviewers = obj.get("reviewers") if isinstance(obj.get("reviewers"), dict) else {}
        tail = {key: obj.get(key) for key in ("total_qa", "dispatch", "merge")}
    else:
        producers = getattr(obj, "producers", None) or []
        reviewers = getattr(obj, "reviewers", None) or {}
        tail = {
            key: getattr(obj, key, None)
            for key in ("total_qa", "dispatch", "merge")
        }
    by_disc: Dict[str, Dict[str, Any]] = {}
    for raw in producers:
        spec = _spec_dict(raw)
        disc = str(
            spec.get("discipline")
            if isinstance(raw, Mapping)
            else getattr(raw, "discipline", "")
        ).strip().lower()
        if disc and disc not in by_disc:
            by_disc[disc] = spec
    ordered: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(reviewers, Mapping):
        for disc in ("art", "narrative", "system", "audio"):
            if disc in reviewers:
                spec = _spec_dict(reviewers.get(disc))
                if spec:
                    ordered.append((f"reviewer:{disc}", spec))
    for disc in ("art", "narrative", "system", "audio"):
        if disc in by_disc:
            ordered.append((f"producer:{disc}", by_disc[disc]))
    for key in ("total_qa", "dispatch", "merge"):
        spec = _spec_dict(tail.get(key))
        if spec:
            ordered.append((key, spec))
    return ordered


def _pick_pool_visual_entry(
    entries: Any, *, pool_mode: str, allow_cli: bool
) -> Optional[Dict[str, Any]]:
    if not isinstance(entries, (list, tuple)):
        return None
    scored: List[Tuple[int, int, str, Dict[str, Any]]] = []
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        if raw.get("enabled") is False or raw.get("available") is False:
            continue
        if str(raw.get("modality") or "chat").strip().lower() != "chat":
            continue
        if str(raw.get("probe_status") or "").strip().lower() == "fail":
            continue
        adapter = str(raw.get("adapter") or "api").strip().lower()
        if adapter not in ("api", "cli"):
            continue
        if adapter == "cli" and not allow_cli:
            continue
        model = str(raw.get("model") or "").strip()
        if not model or is_banned_model(model):
            continue
        tags = {str(t).strip().lower() for t in (raw.get("tags") or []) if str(t).strip()}
        tag_score = sum(weight for tag, weight in _VISUAL_CRAFT_POOL_TAG_WEIGHTS if tag in tags)
        health_rank = 0 if str(raw.get("probe_status") or "").strip().lower() == "ok" else 1
        # Higher tag_score is preferred; ties fall back to healthy status, then model id.
        scored.append((-tag_score, health_rank, model.lower(), dict(raw)))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return scored[0][3]


def resolve_visual_polish_model(
    roster_or_pool: Any = None,
    *,
    visual_craft: Any = None,
    pool_mode: Optional[str] = None,
    allow_cli: bool = False,
) -> Dict[str, Any]:
    """Resolve the VISUAL-POLISH model: optional advanced override or auto high-aesthetic tier.

    Top-level 5-slot model library stays unchanged. When no ``visual_craft`` override is
    configured, auto-routes to the high-aesthetic slot (architect → creative → vision_qa
    → engineer → fast_utility), Roster high-aesthetic role, or local pool model tagged
    ``architect``/``creative``/``art``/``vision``. Returns a secret-free dict: any API key
    value is never included (only ``api_key_env`` + ``has_api_key``).
    """
    obj = roster_or_pool
    mode = _visual_pool_mode(obj, pool_mode)
    override_raw = visual_craft
    if override_raw is None:
        getter = getattr(obj, "get_visual_craft_override", None)
        if callable(getter):
            try:
                override_raw = getter()
            except Exception:
                override_raw = None
        elif isinstance(obj, Mapping):
            override_raw = obj.get("visual_craft")
        else:
            override_raw = getattr(obj, "visual_craft", None)
    if override_raw not in (None, "", {}):
        if not isinstance(override_raw, dict):
            if isinstance(override_raw, Mapping):
                override_raw = dict(override_raw)
            else:
                override_dict = _spec_dict(override_raw)
                if override_dict:
                    override_raw = override_dict
        normalized = _normalize_visual_craft_override(override_raw)
        if normalized is None:
            raise PoolModeError(
                "ERR_VISUAL_CRAFT_INVALID",
                "visual_craft 覆写必须为 JSON 对象。",
                {"field": "visual_craft"},
            )
        public = _visual_craft_public(normalized)
        public.update({
            "source": "override",
            "resolved_from_slot": VISUAL_CRAFT_SLOT_ID,
            "pool_mode": mode,
            "override": True,
        })
        return public

    # Auto-route: model library slots (ModelLibraryStore or snapshot dict/list)
    slots_obj: Any = None
    if hasattr(obj, "_slots"):
        slots_obj = getattr(obj, "_slots")
    elif isinstance(obj, Mapping):
        slots_obj = obj.get("slots")
    if isinstance(slots_obj, list):
        slots_obj = {
            str(item.get("slot")): item
            for item in slots_obj
            if isinstance(item, dict) and item.get("slot")
        }
    if isinstance(slots_obj, dict):
        for slot_id in VISUAL_CRAFT_AUTO_SLOT_PRIORITY:
            spec = slots_obj.get(slot_id)
            if not isinstance(spec, dict):
                continue
            try:
                normalized = normalize_slot_spec(dict(spec))
            except Exception:
                continue
            if _visual_polish_spec_routable(normalized, pool_mode=mode, allow_cli=allow_cli):
                public = _visual_craft_public(normalized)
                public.update({
                    "source": "auto",
                    "resolved_from_slot": slot_id,
                    "pool_mode": mode,
                    "override": False,
                })
                return public

    # Auto-route: Roster high-aesthetic roles
    for role_label, spec in _roster_visual_candidates(obj):
        try:
            normalized = normalize_slot_spec(dict(spec))
        except Exception:
            continue
        if _visual_polish_spec_routable(normalized, pool_mode=mode, allow_cli=allow_cli):
            public = _visual_craft_public(normalized)
            public.update({
                "source": "auto",
                "resolved_from_slot": role_label,
                "pool_mode": mode,
                "override": False,
            })
            return public

    # Auto-route: local model pool entries
    entries: Any = None
    if hasattr(obj, "models"):
        entries = getattr(obj, "models")
    elif isinstance(obj, Mapping):
        entries = obj.get("models")
    elif isinstance(obj, (list, tuple)):
        entries = obj
    picked = _pick_pool_visual_entry(entries, pool_mode=mode, allow_cli=allow_cli)
    if picked is not None:
        try:
            normalized = normalize_slot_spec(dict(picked))
        except Exception:
            normalized = None
        if normalized is not None and _visual_polish_spec_routable(
            normalized, pool_mode=mode, allow_cli=allow_cli
        ):
            public = _visual_craft_public(normalized)
            public.update({
                "source": "auto",
                "resolved_from_slot": "pool",
                "pool_mode": mode,
                "override": False,
            })
            return public

    raise PoolModeError(
        "ERR_VISUAL_CRAFT_UNAVAILABLE",
        "未找到可用的视觉打磨模型：请配置模型库高审美槽位、模型池或显式 visual_craft 覆写。",
        {"pool_mode": mode},
    )

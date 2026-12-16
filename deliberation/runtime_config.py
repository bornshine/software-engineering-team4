from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple
import yaml

from .schemas import AngleCard, DeliberationError, PillarName

ALL_PILLAR_NAMES: Tuple[PillarName, ...] = ("gameplay", "narrative", "art", "audio")

DEFAULT_RUNTIME_CONFIG: Dict[str, Any] = {
    "state_root": ".deliberation/",
    "handoff_root": "handoff/",
    "memory_root": ".deliberation/memory/",
    "angle_deck_path": "data/angle_cards.yaml",
    "policy": {
        "max_skeleton_revisions": 2,
        "max_pile_b_rounds": 2,
        "max_step4_patch_rounds": 2,
        "max_first_5min_concepts": 3,
        "max_anchor_systems": 2,
    },
    "safety": {
        "env_allowlist": {
            "codex-cli": ["OPENAI_API_KEY"],
            "claude-cli": ["ANTHROPIC_API_KEY"],
            "gemini-cli": ["GEMINI_API_KEY"],
        },
        "api_backoff": {"max_retries": 3, "base_sec": 2.0},
    },
    "test_mode": {"all_adapters_mock": False},
}


def deep_merge_dict(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def load_runtime_config(config_path: Path | None, base_dir: Path) -> Dict[str, Any]:
    if config_path is None:
        return dict(DEFAULT_RUNTIME_CONFIG)
    resolved = config_path if config_path.is_absolute() else (base_dir / config_path)
    if not resolved.exists():
        return dict(DEFAULT_RUNTIME_CONFIG)
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise DeliberationError("ERR_CONFIG_INVALID", f"配置文件格式错误: {resolved}")
    return deep_merge_dict(DEFAULT_RUNTIME_CONFIG, raw)


def _parse_angle_section(raw_section: Dict[str, Any]) -> Tuple[List[AngleCard], List[AngleCard]]:
    regular = [
        AngleCard(
            angle_id=str(item["angle_id"]),
            dimension=str(item.get("dimension", "")),
            name=str(item["name"]),
            prompt_hint=str(item["prompt_hint"]),
            is_wildcard=False,
        )
        for item in raw_section.get("regular_angles", [])
    ]
    wildcards = [
        AngleCard(
            angle_id=str(item["angle_id"]),
            dimension=str(item.get("dimension", "")),
            name=str(item["name"]),
            prompt_hint=str(item["prompt_hint"]),
            is_wildcard=True,
        )
        for item in raw_section.get("wildcard_angles", [])
    ]
    if len(regular) < 4 or len(wildcards) < 1:
        raise DeliberationError(
            "ERR_ANGLE_DECK_INVALID",
            "纯角度词卡库每个维度至少需要 4 张常规角度卡与 1 张野生突变角度卡。",
            {"regular_count": len(regular), "wildcard_count": len(wildcards)},
        )
    return regular, wildcards


def load_pillar_angle_decks(deck_path: Path) -> Dict[PillarName, Tuple[List[AngleCard], List[AngleCard]]]:
    """加载四维度完全独立的纯角度词卡库（兼容 v3 分维度 pillar_decks 与旧版 v2 通用库）。"""
    if not deck_path.exists():
        raise DeliberationError("ERR_ANGLE_DECK_MISSING", f"未找到纯角度词卡库: {deck_path}")
    data = yaml.safe_load(deck_path.read_text(encoding="utf-8")) or {}
    pillar_decks_raw = data.get("pillar_decks")
    if isinstance(pillar_decks_raw, dict) and pillar_decks_raw:
        decks: Dict[PillarName, Tuple[List[AngleCard], List[AngleCard]]] = {}
        fallback_section = pillar_decks_raw.get("gameplay") or next(iter(pillar_decks_raw.values()))
        for p in ALL_PILLAR_NAMES:
            sec = pillar_decks_raw.get(p) if isinstance(pillar_decks_raw.get(p), dict) else fallback_section
            decks[p] = _parse_angle_section(sec)
        return decks
    reg, wild = _parse_angle_section(data)
    return {p: (list(reg), list(wild)) for p in ALL_PILLAR_NAMES}


def load_angle_deck(deck_path: Path) -> Tuple[List[AngleCard], List[AngleCard]]:
    """兼容入口：返回全部维度的常规角度与野生角度列表。"""
    decks = load_pillar_angle_decks(deck_path)
    regular: List[AngleCard] = []
    wildcards: List[AngleCard] = []
    seen_reg: set[str] = set()
    seen_wild: set[str] = set()
    for p in ALL_PILLAR_NAMES:
        reg, wild = decks[p]
        for a in reg:
            if a.angle_id not in seen_reg:
                regular.append(a)
                seen_reg.add(a.angle_id)
        for w in wild:
            if w.angle_id not in seen_wild:
                wildcards.append(w)
                seen_wild.add(w.angle_id)
    return regular, wildcards

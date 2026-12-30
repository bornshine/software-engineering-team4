from __future__ import annotations

import re
from typing import Any

from app.models.l2 import AudioAssetContractItem

# Audio ids are the only ids that cross the program/narrative -> WAV producer
# boundary.  Art ids (art_*, sc_*, svg_*) intentionally do not match.
AUDIO_ID_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:sfx|bgm|vo|mus|amb)_[A-Za-z0-9_]+"
)

_AUDIO_PREFIXES = ("sfx_", "bgm_", "vo_", "mus_", "amb_")
_REQ_ATTRS = (
    "system_requirements",
    "scene_requirements",
    "art_requirements",
    "audio_requirements",
)

_DERIVED_LABELS = {
    "sfx_auto_shot": "辅助光弹发射音效（未激活轨自动光弹，独立于主动发射）",
    "sfx_auto_hit": "辅助命中音效（未激活轨自动光弹命中，独立于主动命中）",
    "sfx_auto_slow": "辅助减速音效（未激活轨自动光束减速，独立于手动操作）",
}


def is_audio_asset_id(value: str) -> bool:
    token = str(value or "").strip()
    return token.startswith(_AUDIO_PREFIXES) and bool(AUDIO_ID_PATTERN.fullmatch(token))


def audio_kind_for_id(asset_id: str) -> str:
    if asset_id.startswith(("bgm_", "mus_", "amb_")):
        return "bgm"
    if asset_id.startswith("vo_"):
        return "voice"
    return "sfx"


def extract_audio_ids(value: Any) -> list[str]:
    """Extract audio ids from text or recursively from JSON *values* only.

    Dictionary keys are skipped for parsed JSON so field names never produce
    false positives; a raw string (source code, prompt, JSON text) is scanned
    directly.
    """

    found: list[str] = []

    def _visit(item: Any) -> None:
        if isinstance(item, str):
            found.extend(match.group(0) for match in AUDIO_ID_PATTERN.finditer(item))
        elif isinstance(item, dict):
            for nested in item.values():
                _visit(nested)
        elif isinstance(item, (list, tuple)):
            for nested in item:
                _visit(nested)

    _visit(value)
    return list(dict.fromkeys(found))


def _req_attr(req: Any, name: str, default: Any = "") -> Any:
    if isinstance(req, dict):
        return req.get(name, default)
    return getattr(req, name, default)


def _req_text(req: Any) -> str:
    return " ".join(
        str(_req_attr(req, field, "") or "")
        for field in ("title", "description", "acceptance_criteria")
    )


def build_audio_contract(bundle: Any) -> list[AudioAssetContractItem]:
    """Build the authoritative audio ledger from an L1 frozen bundle.

    Rules:
    1. Every audio asset declared by an audio requirement is registered.
    2. Audio ids explicitly referenced by other requirements (for example a
       scene requirement's alarm cue) are registered too.
    3. When the plan requires an independent auditory cue for unactivated-track
       auto projectiles/slow effects, deterministic, namespaced ids are added
       once and become part of the same ledger.  Generators must reference
       these ids instead of inventing variants at random.

    The order is stable: audio requirements first, then cross-references, then
    derived ids.  This also keeps the legacy single-anchor WAV path mapping
    stable for existing projects.
    """

    if bundle is None:
        return []

    entries: dict[str, dict[str, Any]] = {}

    def _add(
        asset_id: str,
        *,
        label: str,
        source_req_id: str,
        derived: bool = False,
    ) -> None:
        token = str(asset_id or "").strip()
        if not is_audio_asset_id(token):
            return
        item = entries.get(token)
        if item is None:
            item = {
                "asset_id": token,
                "kind": audio_kind_for_id(token),
                "label": label or token,
                "source_req_ids": [],
                "derived": derived,
            }
            entries[token] = item
        elif not item["label"] and label:
            item["label"] = label
        if source_req_id and source_req_id not in item["source_req_ids"]:
            item["source_req_ids"].append(source_req_id)

    audio_reqs = list(getattr(bundle, "audio_requirements", []) or [])
    other_reqs: list[Any] = []
    for attr in _REQ_ATTRS:
        if attr == "audio_requirements":
            continue
        other_reqs.extend(list(getattr(bundle, attr, []) or []))

    # 1. Declared audio requirements.
    for req in audio_reqs:
        req_id = str(_req_attr(req, "req_id", "") or "")
        title = str(_req_attr(req, "title", "") or "")
        for asset_id in list(_req_attr(req, "asset_ids", []) or []):
            _add(str(asset_id), label=title, source_req_id=req_id)
        for asset_id in extract_audio_ids(_req_text(req)):
            _add(asset_id, label=title, source_req_id=req_id)

    # 2. Cross-discipline references to the audio ledger.
    for req in other_reqs:
        req_id = str(_req_attr(req, "req_id", "") or "")
        title = str(_req_attr(req, "title", "") or "")
        for asset_id in list(_req_attr(req, "asset_ids", []) or []):
            if is_audio_asset_id(str(asset_id)):
                _add(str(asset_id), label=title, source_req_id=req_id)
        for asset_id in extract_audio_ids(_req_text(req)):
            _add(asset_id, label=title, source_req_id=req_id)

    all_reqs = [*other_reqs, *audio_reqs]
    tagged_texts: list[tuple[str, str]] = [
        (str(_req_attr(req, "req_id", "") or ""), _req_text(req)) for req in all_reqs
    ]

    assist_hit_sources = [
        req_id
        for req_id, text in tagged_texts
        if "辅助命中" in text
        or "自动光弹" in text
        or ("自动" in text and "命中" in text and ("辅助" in text or "未激活轨" in text))
    ]
    if assist_hit_sources:
        if "sfx_hit" in entries:
            for req_id in assist_hit_sources:
                _add(
                    "sfx_auto_hit",
                    label=_DERIVED_LABELS["sfx_auto_hit"],
                    source_req_id=req_id,
                    derived=True,
                )
        if "sfx_shot" in entries:
            for req_id in assist_hit_sources:
                _add(
                    "sfx_auto_shot",
                    label=_DERIVED_LABELS["sfx_auto_shot"],
                    source_req_id=req_id,
                    derived=True,
                )

    assist_slow_sources = [
        req_id
        for req_id, text in tagged_texts
        if ("自动光束" in text and "减速" in text)
        or ("辅助" in text and "减速" in text and ("独立" in text or "标识" in text or "徽记" in text))
    ]
    if assist_slow_sources and any(item["kind"] == "sfx" for item in entries.values()):
        for req_id in assist_slow_sources:
            _add(
                "sfx_auto_slow",
                label=_DERIVED_LABELS["sfx_auto_slow"],
                source_req_id=req_id,
                derived=True,
            )

    return [AudioAssetContractItem(**item) for item in entries.values()]


def effective_audio_contract(pkg: Any) -> list[AudioAssetContractItem]:
    """Return the package contract, falling back to legacy audio task ids.

    Test doubles and old callers may build WaveTaskPackage without the new
    field.  In that case the audio task's declared asset ids are still treated
    as the registered audio set, preserving backwards compatibility.
    """

    explicit = list(getattr(pkg, "audio_contract", None) or [])
    if explicit:
        return explicit
    ids: list[str] = []
    for task in getattr(pkg, "tasks", []) or []:
        if getattr(task, "discipline", "") == "audio":
            ids.extend(list(getattr(task, "asset_ids", []) or []))
    return [
        AudioAssetContractItem(
            asset_id=asset_id,
            kind=audio_kind_for_id(asset_id),
            label=asset_id,
        )
        for asset_id in dict.fromkeys(ids)
        if is_audio_asset_id(asset_id)
    ]


def format_audio_contract_for_prompt(items: list[AudioAssetContractItem]) -> str:
    if not items:
        return "本切片没有已登记的音频资产；不得引用或自行编造任何 sfx_/bgm_/vo_ 音频ID。"
    registered = {item.asset_id for item in items}
    lines = [
        f"- {item.asset_id} [{item.kind}]：{item.label}"
        for item in items
    ]
    parts = [
        "权威音频资产契约（以下ID均会由确定性音频流水线合成并登记到 asset_manifest.json）：\n"
        + "\n".join(lines)
        + "\n引用规则：程序中的音效/BGM/语音键值、叙事JSON中的音频字段只能逐字引用以上清单中的ID；"
        "禁止自行命名、改造、缩写或使用任何清单外的音频别名（例如把已登记音效改写成其它名字属于违规）。"
    ]
    # Only name IDs that are actually registered in this contract. Naming an
    # unregistered helper id (e.g. sfx_fail / vo_keeper_whisper / sfx_auto_*)
    # would contradict the "use only listed IDs" rule and the mechanical gate.
    assist_roles = [
        ("辅助光弹发射", "sfx_auto_shot"),
        ("辅助命中", "sfx_auto_hit"),
        ("辅助减速", "sfx_auto_slow"),
    ]
    present_assist = [f"{label}使用 {asset_id}" for label, asset_id in assist_roles if asset_id in registered]
    if present_assist:
        parts.append("未激活轨的" + "、".join(present_assist) + "。")
    else:
        parts.append(
            "未激活轨的辅助光弹发射、辅助命中、辅助减速若清单中没有对应的已登记辅助音效，"
            "必须省略或复用清单内最接近的已登记音效，不得虚构新ID。"
        )
    special: list[str] = []
    if "sfx_fail" in registered:
        special.append("失败熄灯收束优先使用 sfx_fail")
    if "vo_keeper_whisper" in registered:
        special.append("守塔人低语使用 vo_keeper_whisper")
    if special:
        parts.append("；".join(special) + "。")
    parts.append("清单未提供的音效必须省略或复用清单内最接近的已登记音效，不得虚构新ID。")
    return "".join(parts)

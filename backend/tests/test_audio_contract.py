from __future__ import annotations

from types import SimpleNamespace

from app.services.audio_contract import (
    build_audio_contract,
    extract_audio_ids,
    format_audio_contract_for_prompt,
)
from app.models.l2 import AudioAssetContractItem


def _req(req_id: str, title: str, description: str = "", asset_ids: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        req_id=req_id,
        title=title,
        description=description,
        acceptance_criteria="",
        asset_ids=asset_ids or [],
    )


def test_build_audio_contract_from_frozen_bundle_with_safe_derived_ids() -> None:
    bundle = SimpleNamespace(
        system_requirements=[
            _req(
                "SYS-1",
                "辅助命中与减速独立标识",
                "未激活轨自动光弹命中敌人时有独立听觉标识；未激活轨自动光束减速敌人时有独立减速标识。",
            )
        ],
        scene_requirements=[
            _req("SC-1", "核心告急警报", "核心告急时播放告警音 sfx_alarm_pulse"),
        ],
        art_requirements=[],
        audio_requirements=[
            _req("AU-1", "主动光弹与命中", asset_ids=["sfx_shot", "sfx_hit"]),
            _req("AU-2", "点击切换", asset_ids=["sfx_click"]),
            _req("AU-3", "失败熄灯与低语", asset_ids=["sfx_fail", "vo_keeper_whisper"]),
            _req("AU-4", "守夜环境音", asset_ids=["bgm_night_sea"]),
        ],
    )

    items = build_audio_contract(bundle)
    ids = [item.asset_id for item in items]

    # Declared audio assets keep their deterministic order first.
    assert ids[:7] == [
        "sfx_shot",
        "sfx_hit",
        "sfx_click",
        "sfx_fail",
        "vo_keeper_whisper",
        "bgm_night_sea",
        "sfx_alarm_pulse",
    ]
    # Safe namespaced ids are derived from requirement semantics, never from LLM
    # guesswork, and are stable across repeated builds.
    assert ids[7:] == ["sfx_auto_hit", "sfx_auto_shot", "sfx_auto_slow"]
    assert [item.asset_id for item in build_audio_contract(bundle)] == ids
    by_id = {item.asset_id: item for item in items}
    assert by_id["sfx_alarm_pulse"].source_req_ids == ["SC-1"]
    for derived in ("sfx_auto_hit", "sfx_auto_shot", "sfx_auto_slow"):
        assert by_id[derived].derived is True
        assert "SYS-1" in by_id[derived].source_req_ids
    assert by_id["vo_keeper_whisper"].kind == "voice"
    assert by_id["bgm_night_sea"].kind == "bgm"

    prompt = format_audio_contract_for_prompt(items)
    assert "权威音频资产契约" in prompt
    assert "sfx_fail" in prompt and "sfx_auto_hit" in prompt
    assert "禁止自行命名" in prompt


def test_build_audio_contract_without_audio_requirements_is_empty() -> None:
    bundle = SimpleNamespace(
        system_requirements=[_req("SYS-1", "移动主角", "使用方向键移动")],
        scene_requirements=[],
        art_requirements=[],
        audio_requirements=[],
    )
    assert build_audio_contract(bundle) == []
    prompt = format_audio_contract_for_prompt([])
    assert "不得引用或自行编造" in prompt


def test_prompt_never_names_unregistered_audio_ids() -> None:
    """BUD/TWK/HUM-03 regression: the prompt must only mention registered IDs.

    A real project registered only amb_*/sfx_*/ui_* ids without sfx_fail,
    vo_keeper_whisper or sfx_auto_*; the old shared formatter still told the
    model to use those unregistered ids, so every generation was rejected by
    the audio_asset_contract hard gate.
    """

    items = [
        AudioAssetContractItem(asset_id="amb_night_sea", kind="bgm", label="守夜夜间海声环境音"),
        AudioAssetContractItem(asset_id="sfx_beam_sweep", kind="sfx", label="主光束扫射"),
        AudioAssetContractItem(asset_id="ui_night_log_card", kind="sfx", label="夜志卡片"),
    ]
    prompt = format_audio_contract_for_prompt(items)
    assert "权威音频资产契约" in prompt
    for registered in ("amb_night_sea", "sfx_beam_sweep", "ui_night_log_card"):
        assert registered in prompt
    for unregistered in (
        "sfx_fail",
        "vo_keeper_whisper",
        "sfx_auto_shot",
        "sfx_auto_hit",
        "sfx_auto_slow",
    ):
        assert unregistered not in prompt


def test_prompt_mentions_only_registered_special_ids() -> None:
    items = [
        AudioAssetContractItem(asset_id="sfx_fail", kind="sfx", label="失败熄灯"),
        AudioAssetContractItem(asset_id="sfx_auto_hit", kind="sfx", label="辅助命中", derived=True),
        AudioAssetContractItem(asset_id="bgm_night_sea", kind="bgm", label="守夜环境音"),
    ]
    prompt = format_audio_contract_for_prompt(items)
    assert "sfx_fail" in prompt and "sfx_auto_hit" in prompt
    for unregistered in ("vo_keeper_whisper", "sfx_auto_shot", "sfx_auto_slow"):
        assert unregistered not in prompt


def test_extract_audio_ids_scans_values_not_json_keys() -> None:
    payload = {
        "sfx_defeat": "this key must not be reported",
        "ending_copy": {"defeat_sfx": "失败音 sfx_fail", "wav": "assets/audio/sfx_hit.wav"},
        "ids": ["vo_keeper_whisper", "hero_sprite", "art_night_sea_bg"],
        "labeled": "alarm: [sfx_alarm_pulse]",
    }
    assert extract_audio_ids(payload) == [
        "sfx_fail",
        "sfx_hit",
        "vo_keeper_whisper",
        "sfx_alarm_pulse",
    ]

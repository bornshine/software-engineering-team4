"""L1 controlled revision tests for REV-01 / REV-02 / REV-03 and CON-02.

All tests reuse the isolated fake-LLM environment from test_l1_pipeline and
never touch the real ``.data`` directory or local model pool configuration.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.errors import WorkbenchError
from app.models.l1 import L1ApplyRevisionRequest, L1FreezeRequest
from app.services.l1_engine import compute_canonical_sha256

from test_l1_pipeline import FakeLLMClient, _make_env, _run_mock_to_step4


def _set_execution_mode(db: Any, pid: str, mode: str) -> None:
    with db.write() as conn:
        conn.execute("UPDATE projects SET execution_mode = ? WHERE project_id = ?", (mode, pid))


async def _frozen_env(tmp_path: Path, llm_client: Any = None) -> tuple[Any, Any, Any, Any, Any, str]:
    settings, db, bus, projects, engine = _make_env(tmp_path, llm_client)
    pid = await _run_mock_to_step4(engine, projects)
    await engine.run_audit(pid)
    engine.freeze_bundle(
        pid,
        L1FreezeRequest(director_name="冻结导演", enabled_golden_sparks=["spark_daily_seed"]),
    )
    return settings, db, bus, projects, engine, pid


def _snapshot_names(settings: Any, pid: str) -> list[str]:
    base = settings.specs_dir / pid
    if not base.exists():
        return []
    return sorted(p.name for p in base.iterdir())


def _request(**overrides: Any) -> L1ApplyRevisionRequest:
    data: dict[str, Any] = {
        "adjudication_case_id": "case_rev_default",
        "base_spec_version": "1.0.0",
        "revision_summary": "legacy 摘要",
        "raw_requirement": "将高潮期押注节点调整为最多 2 次并强化预警反馈。",
        "affected_req_ids": ["SYS-002"],
        "director_name": "人类导演甲",
    }
    data.update(overrides)
    return L1ApplyRevisionRequest(**data)


def _model_output(*patches: dict[str, Any], note: str = "") -> dict[str, Any]:
    return {"updated_requirements": list(patches), "revision_decision_note": note}


def _architect_handler(payload: dict[str, Any], seen_prompts: list[str] | None = None) -> Any:
    def handler(schema: Any, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], dict[str, Any]]:
        if seen_prompts is not None:
            seen_prompts.append(user_prompt)
        return payload, {"family": "fake-architect"}

    return handler


# ---------------------------------------------------------------------------
# REV-01 authoritative human requirement
# ---------------------------------------------------------------------------


async def test_rev01_raw_human_requirement_verbatim_in_record_history_snapshot_and_prompt(tmp_path: Path) -> None:
    """[REV-01] 人工原始要求逐字进入修订记录、冻结包与不可变快照，模型总结语无法覆盖。"""
    raw = (
        "【人类裁决原文·REV-01】将高潮期押注节点调整为最多 2 次并强化预警反馈；"
        "不得弱化、不得截断：保留尾部标记 ABC-123！\n第二行原样保留，含全角标点与空格。"
    )
    summary_should_not_win = "模型或旧字段总结：只调整一点点。"
    model_note = "模型自行总结：已完成微调（此句不得覆盖原始要求）。"
    prompts: list[str] = []
    model_payload = _model_output(
        {
            "req_id": "SYS-002",
            "description": "高潮期押注节点最多触发 2 次，并在达到上限前给出醒目预警反馈。",
        },
        note=model_note,
    )
    fake = FakeLLMClient(handlers={"architect": _architect_handler(model_payload, prompts)})
    settings, db, _bus, _projects, engine, pid = await _frozen_env(tmp_path, fake)
    _set_execution_mode(db, pid, "real")
    baseline = engine.get_state(pid)
    assert baseline.frozen_bundle is not None
    baseline_bundle_dump = baseline.frozen_bundle.model_dump()

    result = await engine.apply_controlled_revision(
        pid,
        _request(
            adjudication_case_id="case_rev01",
            raw_requirement=raw,
            revision_summary=summary_should_not_win,
            revision_requirement="另一个别名不应覆盖 raw_requirement",
            affected_req_ids=["SYS-002"],
            director_name="裁决人·导演甲",
        ),
    )

    assert result.frozen_bundle is not None
    assert result.frozen_bundle.spec_version == "1.1.0"
    record = result.frozen_bundle.revision_record
    assert record is not None
    assert record.raw_requirement == raw
    assert record.revision_requirement == raw
    assert record.revision_summary == raw
    assert record.summary == raw
    assert record.adjudication_case_id == "case_rev01"
    assert record.base_spec_version == "1.0.0"
    assert record.spec_version == "1.1.0"
    assert record.authorized_by == "裁决人·导演甲"
    assert record.applied_at
    assert record.affected_req_ids == ["SYS-002"]
    # The model's own note is kept only as a separate note, never as the raw requirement.
    assert record.model_note == model_note
    assert record.raw_requirement != record.model_note

    history = result.revision_history[-1]
    assert history["raw_requirement"] == raw
    assert history["revision_requirement"] == raw
    assert history["revision_summary"] == raw
    assert history["summary"] == raw
    assert history["adjudication_case_id"] == "case_rev01"
    assert history["authorized_by"] == "裁决人·导演甲"
    assert history["applied_at"]
    assert result.revisions[-1].raw_requirement == raw
    assert result.frozen_bundle.revision_history[-1]["raw_requirement"] == raw
    saved = engine.get_state(pid)
    assert saved.revision_history[-1]["raw_requirement"] == raw
    assert saved.frozen_bundle is not None
    assert saved.frozen_bundle.revision_record is not None
    assert saved.frozen_bundle.revision_record.raw_requirement == raw

    snap_v11 = Path(result.frozen_bundle.snapshot_dir)
    revision_doc = json.loads((snap_v11 / "revision.json").read_text(encoding="utf-8"))
    assert revision_doc["raw_requirement"] == raw
    assert revision_doc["adjudication_case_id"] == "case_rev01"
    assert revision_doc["authorized_by"] == "裁决人·导演甲"
    manifest = json.loads((snap_v11 / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["raw_requirement"] == raw
    assert manifest["revision"]["raw_requirement"] == raw
    assert manifest["adjudication_case_id"] == "case_rev01"
    assert "revision.json" in manifest["files"]
    assert manifest["canonical_sha256"] == compute_canonical_sha256(snap_v11) == result.frozen_bundle.canonical_sha256

    # The authoritative prompt carries the raw requirement verbatim.
    assert len(prompts) == 1
    assert raw in prompts[0]
    assert summary_should_not_win not in prompts[0]

    # New frozen bundle is the single downstream authority and carries the real rewrite.
    sys002 = next(r for r in result.frozen_bundle.system_requirements if r.req_id == "SYS-002")
    assert sys002.description == "高潮期押注节点最多触发 2 次，并在达到上限前给出醒目预警反馈。"
    # Old frozen snapshot/version is untouched and still verifiable.
    old_snap = settings.specs_dir / pid / "v1.0.0"
    assert old_snap.exists()
    assert compute_canonical_sha256(old_snap) == baseline_bundle_dump["canonical_sha256"]
    assert "revision.json" not in [p.name for p in old_snap.iterdir()]


# ---------------------------------------------------------------------------
# REV-02 scope boundary: human structural requests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "新增一条需求 REQ-999 用于结算界面。",
        "删除需求 SYS-003，不再需要该节点。",
        "调整模块结构，把系统模块拆成两个模块。",
        "把 SYS-002 的所属模块改为 mod_art。",
        "将 SYS-002 的需求编号改为 SYS-999。",
        "把 SYS-002 的资产归属改到美术组。",
        "重新规划切片划分，把 SYS-002 移到新的切片里。",
    ],
)
async def test_rev02_human_out_of_scope_structural_request_rejected_keeps_state(tmp_path: Path, raw: str) -> None:
    """[REV-02] 人工诉求涉及增删需求/模块结构/编号/资产归属/切片划分时必须拒绝且保持原冻结版本。"""
    _settings, _db, _bus, _projects, engine, pid = await _frozen_env(tmp_path)
    before = engine.get_state(pid)
    assert before.frozen_bundle is not None
    before_version = before.frozen_bundle.spec_version
    before_sha = before.frozen_bundle.canonical_sha256
    before_history_len = len(before.revision_history)
    before_revisions_len = len(before.revisions)
    before_snaps = _snapshot_names(engine.settings, pid)

    with pytest.raises(WorkbenchError) as excinfo:
        await engine.apply_controlled_revision(
            pid,
            _request(
                adjudication_case_id="case_rev02_human",
                raw_requirement=raw,
                revision_summary="看似无害的摘要",
                affected_req_ids=["SYS-002"],
            ),
        )
    err = excinfo.value
    assert err.envelope.code == "VALIDATION_ERROR"
    assert err.envelope.layer == "l1"
    assert "重新规划" in err.envelope.meaning
    assert err.envelope.details.get("reason") == "out_of_scope_structure"

    after = engine.get_state(pid)
    assert after.stage == "FROZEN"
    assert after.frozen_bundle is not None
    assert after.frozen_bundle.spec_version == before_version == "1.0.0"
    assert after.frozen_bundle.canonical_sha256 == before_sha
    assert len(after.revision_history) == before_history_len == 1
    assert len(after.revisions) == before_revisions_len == 0
    assert _snapshot_names(engine.settings, pid) == before_snaps == ["v1.0.0"]
    assert after.frozen_bundle.model_dump() == before.frozen_bundle.model_dump()


async def test_rev02_unknown_or_empty_affected_req_ids_rejected(tmp_path: Path) -> None:
    """[REV-02] 受理范围为空或包含不存在编号时拒绝，不升版。"""
    _settings, _db, _bus, _projects, engine, pid = await _frozen_env(tmp_path)
    before = engine.get_state(pid)

    for bad_ids in ([], ["NOPE-999"], ["SYS-002", "NOPE-999"]):
        with pytest.raises(WorkbenchError) as excinfo:
            await engine.apply_controlled_revision(
                pid,
                _request(affected_req_ids=bad_ids, adjudication_case_id=f"case_bad_{len(bad_ids)}"),
            )
        assert excinfo.value.envelope.code == "VALIDATION_ERROR"

    after = engine.get_state(pid)
    assert after.frozen_bundle is not None
    assert after.frozen_bundle.spec_version == "1.0.0"
    assert after.frozen_bundle.canonical_sha256 == before.frozen_bundle.canonical_sha256
    assert len(after.revision_history) == 1
    assert _snapshot_names(engine.settings, pid) == ["v1.0.0"]


# ---------------------------------------------------------------------------
# REV-02 scope boundary: model output validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        _model_output({"req_id": "SYS-001", "description": "越界修改未受理需求。"}),
        _model_output({"req_id": "NEW-999", "description": "模型擅自新增需求。"}),
        _model_output({"req_id": "SYS-002", "description": "合法描述。", "module_id": "mod_art"}),
        _model_output({"req_id": "SYS-002", "description": "合法描述。", "category": "art"}),
        _model_output({"req_id": "SYS-002", "description": "合法描述。", "asset_ids": ["asset_x"]}),
        _model_output({"req_id": "SYS-002", "title": "合法标题。"}, note="需要重新规划：新增需求并调整切片。"),
    ],
    ids=["other_req_id", "new_req_id", "module_id_key", "category_key", "asset_ids_key", "model_requires_replan"],
)
async def test_rev02_model_out_of_scope_result_rejected_keeps_state(tmp_path: Path, payload: dict[str, Any]) -> None:
    """[REV-02] 模型返回越界需求编号、越界键或要求重新规划时程序化拒绝，原冻结版本不变。"""
    fake = FakeLLMClient(handlers={"architect": _architect_handler(payload)})
    settings, db, _bus, _projects, engine, pid = await _frozen_env(tmp_path, fake)
    _set_execution_mode(db, pid, "real")
    before = engine.get_state(pid)
    assert before.frozen_bundle is not None
    before_sha = before.frozen_bundle.canonical_sha256

    with pytest.raises(WorkbenchError) as excinfo:
        await engine.apply_controlled_revision(
            pid,
            _request(adjudication_case_id="case_rev02_model", affected_req_ids=["SYS-002"]),
        )
    assert excinfo.value.envelope.code in {"VALIDATION_ERROR", "MODEL_FORMAT_INVALID"}

    after = engine.get_state(pid)
    assert after.frozen_bundle is not None
    assert after.frozen_bundle.spec_version == "1.0.0"
    assert after.frozen_bundle.canonical_sha256 == before_sha
    assert after.frozen_bundle.model_dump() == before.frozen_bundle.model_dump()
    assert after.detail_pack.model_dump() == before.detail_pack.model_dump()
    assert len(after.revision_history) == 1
    assert len(after.revisions) == 0
    assert _snapshot_names(settings, pid) == ["v1.0.0"]


# ---------------------------------------------------------------------------
# REV-03 real rewrite, version bump, no-op, failure rollback, idempotency
# ---------------------------------------------------------------------------


async def test_rev03_allowed_fields_written_once_with_single_minor_bump(tmp_path: Path) -> None:
    """[REV-03] 允许字段真实写入新版冻结包，版本仅 +1 小版本，其余内容与旧快照保持不变。"""
    new_title = "高潮期押注上限与预警反馈"
    new_desc = "高潮期押注节点最多触发 2 次，并在第二次前给予预警反馈。"
    new_criteria = "1. 单局押注节点不超过 2 次；2. 达到上限前出现预警反馈；3. 超出时不产生新押注。"
    payload = _model_output(
        {
            "req_id": "SYS-002",
            "title": new_title,
            "description": new_desc,
            "acceptance_criteria": new_criteria,
        }
    )
    fake = FakeLLMClient(handlers={"architect": _architect_handler(payload)})
    settings, db, _bus, _projects, engine, pid = await _frozen_env(tmp_path, fake)
    _set_execution_mode(db, pid, "real")
    before = engine.get_state(pid)
    assert before.frozen_bundle is not None
    before_bundle = before.frozen_bundle.model_copy(deep=True)
    old_snap = settings.specs_dir / pid / "v1.0.0"
    old_sha = compute_canonical_sha256(old_snap)
    old_manifest_text = (old_snap / "manifest.json").read_text(encoding="utf-8")

    result = await engine.apply_controlled_revision(
        pid,
        _request(adjudication_case_id="case_rev03_write", affected_req_ids=["SYS-002"]),
    )
    assert result.frozen_bundle is not None
    bundle = result.frozen_bundle
    assert bundle.spec_version == "1.1.0"
    assert bundle.canonical_sha256 != before_bundle.canonical_sha256

    # Allowed fields really changed in the new authoritative frozen bundle.
    sys002 = next(r for r in bundle.system_requirements if r.req_id == "SYS-002")
    assert sys002.title == new_title
    assert sys002.description == new_desc
    assert sys002.acceptance_criteria == new_criteria
    # Identity / ownership / structure fields unchanged.
    old_sys002 = next(r for r in before_bundle.system_requirements if r.req_id == "SYS-002")
    assert sys002.req_id == old_sys002.req_id
    assert sys002.module_id == old_sys002.module_id
    assert sys002.category == old_sys002.category
    assert sys002.asset_ids == old_sys002.asset_ids
    # Every other requirement is untouched.
    for attr in ("scene_requirements", "art_requirements", "audio_requirements"):
        assert [r.model_dump() for r in getattr(bundle, attr)] == [
            r.model_dump() for r in getattr(before_bundle, attr)
        ]
    others_after = [r.model_dump() for r in bundle.system_requirements if r.req_id != "SYS-002"]
    others_before = [r.model_dump() for r in before_bundle.system_requirements if r.req_id != "SYS-002"]
    assert others_after == others_before
    # Skeleton / modules / anchors / copywriting / constraints / enabled sparks untouched.
    assert [m.model_dump() for m in bundle.modules] == [m.model_dump() for m in before_bundle.modules]
    assert [b.model_dump() for b in bundle.experience_beats] == [b.model_dump() for b in before_bundle.experience_beats]
    assert [a.model_dump() for a in bundle.highlight_anchors] == [
        a.model_dump() for a in before_bundle.highlight_anchors
    ]
    assert bundle.copywriting.model_dump() == before_bundle.copywriting.model_dump()
    assert bundle.hard_constraints.model_dump() == before_bundle.hard_constraints.model_dump()
    assert bundle.enabled_golden_sparks == before_bundle.enabled_golden_sparks
    assert bundle.design_decisions[:-1] == before_bundle.design_decisions
    assert len(bundle.design_decisions) == len(before_bundle.design_decisions) + 1

    # New immutable snapshot matches the frozen bundle and manifest.
    new_snap = Path(bundle.snapshot_dir)
    assert new_snap != old_snap
    assert new_snap.name == "v1.1.0"
    manifest = json.loads((new_snap / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["spec_version"] == "1.1.0"
    assert manifest["canonical_sha256"] == compute_canonical_sha256(new_snap) == bundle.canonical_sha256
    reqs_doc = json.loads((new_snap / "requirements.json").read_text(encoding="utf-8"))
    sys_doc = next(r for r in reqs_doc["system_requirements"] if r["req_id"] == "SYS-002")
    assert sys_doc["title"] == new_title
    assert sys_doc["description"] == new_desc
    assert sys_doc["acceptance_criteria"] == new_criteria
    assert sys_doc["module_id"] == old_sys002.module_id
    # Old snapshot untouched.
    assert compute_canonical_sha256(old_snap) == old_sha == before_bundle.canonical_sha256
    assert (old_snap / "manifest.json").read_text(encoding="utf-8") == old_manifest_text

    # Traceable record of what changed.
    record = bundle.revision_record
    assert record is not None
    assert record.changed_req_ids == ["SYS-002"]
    assert sorted(record.changed_fields) == ["acceptance_criteria", "description", "title"]
    assert {(c["req_id"], c["field"]) for c in record.changes} == {
        ("SYS-002", "title"),
        ("SYS-002", "description"),
        ("SYS-002", "acceptance_criteria"),
    }
    history = result.revision_history[-1]
    assert history["base_spec_version"] == "1.0.0"
    assert history["spec_version"] == "1.1.0"
    assert history["changed_req_ids"] == "SYS-002"
    assert len(result.revision_history) == 2
    assert len(result.revisions) == 1
    assert _snapshot_names(settings, pid) == ["v1.0.0", "v1.1.0"]


async def test_rev03_no_effective_change_does_not_bump_version_or_write_snapshot(tmp_path: Path) -> None:
    """[REV-03] 模型返回内容与基准一致（无实际变更）时不升版、不写新快照、不改状态。"""
    state_holder: dict[str, Any] = {}

    def handler(schema: Any, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], dict[str, Any]]:
        current = state_holder["engine"].get_state(state_holder["pid"])
        old = next(r for r in current.detail_pack.system_requirements if r.req_id == "SYS-002")
        return (
            _model_output(
                {"req_id": "SYS-002", "title": old.title, "description": old.description},
                note="模型认为无需变化",
            ),
            {"family": "fake-architect"},
        )

    fake = FakeLLMClient(handlers={"architect": handler})
    settings, db, _bus, _projects, engine, pid = await _frozen_env(tmp_path, fake)
    state_holder["engine"] = engine
    state_holder["pid"] = pid
    _set_execution_mode(db, pid, "real")
    before = engine.get_state(pid)
    assert before.frozen_bundle is not None
    before_dump = before.model_dump()

    result = await engine.apply_controlled_revision(
        pid,
        _request(adjudication_case_id="case_rev03_noop", affected_req_ids=["SYS-002"]),
    )
    assert result.frozen_bundle is not None
    assert result.frozen_bundle.spec_version == "1.0.0"
    assert result.model_dump() == before_dump
    assert len(result.revision_history) == 1
    assert len(result.revisions) == 0
    assert _snapshot_names(settings, pid) == ["v1.0.0"]


async def test_rev03_model_failure_keeps_original_and_retry_bumps_exactly_once(tmp_path: Path) -> None:
    """[REV-03] 模型失败保持原版本可重试；重试成功只升版一次，再次重放幂等不重复升版。"""
    payload = _model_output({"req_id": "SYS-002", "description": "重试后写入的真实改案描述：押注最多 2 次并预警。"})
    fake = FakeLLMClient(
        handlers={"architect": _architect_handler(payload)},
        fail_slots={"architect": WorkbenchError("MODEL_UNAVAILABLE", meaning="真实模式模型暂不可用（测试阻断）")},
    )
    settings, db, _bus, _projects, engine, pid = await _frozen_env(tmp_path, fake)
    _set_execution_mode(db, pid, "real")
    req = _request(adjudication_case_id="case_rev03_retry", affected_req_ids=["SYS-002"])

    with pytest.raises(WorkbenchError) as excinfo:
        await engine.apply_controlled_revision(pid, req)
    assert excinfo.value.envelope.code == "MODEL_UNAVAILABLE"
    after_fail = engine.get_state(pid)
    assert after_fail.frozen_bundle is not None
    assert after_fail.frozen_bundle.spec_version == "1.0.0"
    assert len(after_fail.revision_history) == 1
    assert len(after_fail.revisions) == 0
    assert _snapshot_names(settings, pid) == ["v1.0.0"]
    calls_after_fail = len(fake.calls)

    # Retry the same order after the transient model failure.
    fake.fail_slots.clear()
    first = await engine.apply_controlled_revision(pid, req)
    assert first.frozen_bundle is not None
    assert first.frozen_bundle.spec_version == "1.1.0"
    assert len(first.revision_history) == 2
    assert len(first.revisions) == 1
    calls_after_success = len(fake.calls)
    assert calls_after_success == calls_after_fail + 1
    snap_sha = first.frozen_bundle.canonical_sha256
    sys002 = next(r for r in first.frozen_bundle.system_requirements if r.req_id == "SYS-002")
    assert sys002.description == "重试后写入的真实改案描述：押注最多 2 次并预警。"

    # Idempotent replay of the exact same order: no second bump, no extra LLM call.
    second = await engine.apply_controlled_revision(pid, req)
    assert second.frozen_bundle is not None
    assert second.frozen_bundle.spec_version == "1.1.0"
    assert second.frozen_bundle.canonical_sha256 == snap_sha
    assert len(second.revision_history) == 2
    assert len(second.revisions) == 1
    assert len(fake.calls) == calls_after_success
    assert _snapshot_names(settings, pid) == ["v1.0.0", "v1.1.0"]

    # A different case based on the stale version is rejected, not stacked on top.
    with pytest.raises(WorkbenchError) as stale:
        await engine.apply_controlled_revision(
            pid,
            _request(adjudication_case_id="case_rev03_stale", base_spec_version="1.0.0", affected_req_ids=["SYS-002"]),
        )
    assert stale.value.envelope.code == "STATE_CONFLICT"
    assert engine.get_state(pid).frozen_bundle.spec_version == "1.1.0"
    # Reusing the same case id with a different raw requirement is an idempotency conflict.
    with pytest.raises(WorkbenchError) as conflict:
        await engine.apply_controlled_revision(
            pid,
            _request(
                adjudication_case_id="case_rev03_retry",
                base_spec_version="1.1.0",
                raw_requirement="另一个不同的原始要求",
                affected_req_ids=["SYS-002"],
            ),
        )
    assert conflict.value.envelope.code == "IDEMPOTENCY_CONFLICT"
    assert engine.get_state(pid).frozen_bundle.spec_version == "1.1.0"


async def test_rev03_snapshot_write_failure_leaves_no_new_version_or_orphan_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[REV-03] 快照写入中途失败时清理半成品，原版本仍可用，无孤儿快照。"""
    _settings, _db, _bus, _projects, engine, pid = await _frozen_env(tmp_path)
    settings = engine.settings
    before = engine.get_state(pid)
    assert before.frozen_bundle is not None
    before_sha = before.frozen_bundle.canonical_sha256
    original_write = engine._write_immutable_snapshot

    def failing_write(**kwargs: Any) -> tuple[str, str]:
        # Simulate a write that partially created the target version dir before failing.
        target = settings.specs_dir / pid / f"v{kwargs['spec_version']}"
        target.mkdir(parents=True, exist_ok=True)
        (target / "master_plan.md").write_text("partial write before crash", encoding="utf-8")
        raise OSError("simulated disk full during snapshot write")

    monkeypatch.setattr(engine, "_write_immutable_snapshot", failing_write)
    with pytest.raises(OSError):
        await engine.apply_controlled_revision(
            pid,
            _request(adjudication_case_id="case_rev03_write_fail", affected_req_ids=["SYS-002"]),
        )
    after_fail = engine.get_state(pid)
    assert after_fail.frozen_bundle is not None
    assert after_fail.frozen_bundle.spec_version == "1.0.0"
    assert after_fail.frozen_bundle.canonical_sha256 == before_sha
    assert len(after_fail.revision_history) == 1
    assert len(after_fail.revisions) == 0
    assert _snapshot_names(settings, pid) == ["v1.0.0"]
    assert not (settings.specs_dir / pid / "v1.1.0").exists()

    # A failure while persisting state after the snapshot was written must also
    # roll back the freshly written snapshot.
    monkeypatch.setattr(engine, "_write_immutable_snapshot", original_write)

    def failing_save(project_id: str, l1: Any) -> Any:
        raise OSError("simulated database failure after snapshot write")

    monkeypatch.setattr(engine.projects, "save_l1", failing_save)
    with pytest.raises(OSError):
        await engine.apply_controlled_revision(
            pid,
            _request(adjudication_case_id="case_rev03_save_fail", affected_req_ids=["SYS-002"]),
        )
    after_save_fail = engine.get_state(pid)
    assert after_save_fail.frozen_bundle is not None
    assert after_save_fail.frozen_bundle.spec_version == "1.0.0"
    assert after_save_fail.frozen_bundle.canonical_sha256 == before_sha
    assert len(after_save_fail.revision_history) == 1
    assert _snapshot_names(settings, pid) == ["v1.0.0"]
    assert not (settings.specs_dir / pid / "v1.1.0").exists()
    # Original version snapshot still intact and verifiable.
    old_snap = settings.specs_dir / pid / "v1.0.0"
    assert compute_canonical_sha256(old_snap) == before_sha


async def test_rev03_idempotent_retry_in_mock_mode_bumps_only_once(tmp_path: Path) -> None:
    """[REV-03] mock 模式同一改案重试只升一次版本，内容与快照均不重复生成。"""
    settings, _db, _bus, _projects, engine, pid = await _frozen_env(tmp_path)
    req = _request(adjudication_case_id="case_rev03_mock", affected_req_ids=["SYS-002"])
    first = await engine.apply_controlled_revision(pid, req)
    assert first.frozen_bundle is not None
    assert first.frozen_bundle.spec_version == "1.1.0"
    first_sha = first.frozen_bundle.canonical_sha256
    first_dump = first.model_dump()
    second = await engine.apply_controlled_revision(pid, req)
    assert second.model_dump() == first_dump
    assert second.frozen_bundle is not None
    assert second.frozen_bundle.spec_version == "1.1.0"
    assert second.frozen_bundle.canonical_sha256 == first_sha
    assert len(second.revision_history) == 2
    assert len(second.revisions) == 1
    assert _snapshot_names(settings, pid) == ["v1.0.0", "v1.1.0"]


# ---------------------------------------------------------------------------
# CON-02 long-running L1 tasks job records
# ---------------------------------------------------------------------------


async def test_con02_l1_fill_and_audit_record_completed_jobs(tmp_path: Path) -> None:
    """[CON-02] L1 长任务 fill_details 与 run_audit 注册并收尾 layer=l1 的 job 记录。"""
    _settings, _db, _bus, projects, engine = _make_env(tmp_path)
    pid = await _run_mock_to_step4(engine, projects)
    await engine.run_audit(pid)

    jobs = projects.list_jobs(pid)
    l1_jobs = [j for j in jobs if j["layer"] == "l1"]
    operations = {j["operation"] for j in l1_jobs}
    assert "详细设计展开" in operations
    assert "双轨体检" in operations
    for op in ("详细设计展开", "双轨体检"):
        matching = [j for j in l1_jobs if j["operation"] == op]
        assert matching, f"missing l1 job for {op}"
        assert all(j["status"] == "completed" for j in matching)
        assert all(j["finished_at"] for j in matching)
    assert not any(j["status"] == "running" for j in l1_jobs)

"""L3 governance rule tests: HUM / TWK / ST / CON rules against PRODUCT_PLAN.md.

Every test is tagged with the rule id(s) it guards.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.errors import WorkbenchError
from app.models.governance import CandidateCheckRequest, RecoveryActionRequest, TaskCandidateResponse
from app.models.l2 import MicroTweakOrder
from app.models.l3 import (
    L3GateReleaseRequest,
    L3ManualReviewRequest,
    L3RerunGroupRequest,
    L3RollbackTaskRequest,
    L3RunWaveRequest,
    TaskExecutionRecord,
)
from app.services.l3_engine import (
    ArtifactUnit,
    L3Engine,
    artifact_group_satisfied,
    compute_workspace_fingerprint,
    plan_artifact_groups,
    run_artifact_coverage,
)

from test_l3_pipeline import _build_env, _tree_content


def _awaiting(state: Any) -> list[Any]:
    return sorted(
        (t for t in state.tasks.values() if t.status == "awaiting_manual_review"),
        key=lambda t: t.task_id,
    )


def _nodes(projects: Any, pid: str) -> dict[str, Any]:
    _, _, l2, _ = projects.load_all(pid)
    return {n.node_id: n for n in l2.nodes}


# ---------------------------------------------------------------------------
# HUM-01/02/03/04/07/08 + ST-01 + CON-04/05/06
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hum01_hum02_hum03_hum07_hum08_manual_review_binds_candidate_records_decision_and_merges_once(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    paused = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    assert paused.status == "AWAITING_MANUAL_REVIEW"
    waiting = _awaiting(paused)
    assert [t.task_id for t in waiting] == ["task_foundation"]
    task = waiting[0]

    # [HUM-04][HUM-08] candidate is physically persisted outside the temp sandbox
    cand_dir = Path(task.candidate_dir)
    assert task.candidate_id.startswith("cand_")
    assert task.candidate_version == 1
    assert cand_dir.is_dir() and (cand_dir / "index.html").is_file()
    assert str(cand_dir).startswith(str(settings.data_dir))
    assert str(settings.sandboxes_dir) not in str(cand_dir)
    for rel in task.candidate_files:
        assert (cand_dir / rel).is_file(), rel
    assert task.review_status == "awaiting" and task.auto_qa_passed is True
    # [HUM-01] automatic QA pass is NOT a human approval
    assert task.status == "awaiting_manual_review"
    sandbox_root = settings.sandboxes_dir / pid
    assert not sandbox_root.exists() or [p.name for p in sandbox_root.glob("*")] == []

    # [HUM-01][HUM-08] candidate view API: real preview, mock flag, auto QA flag
    cand = l3.get_task_candidate(pid, task.task_id)
    assert isinstance(cand, TaskCandidateResponse)
    assert cand.project_id == pid and cand.task_id == task.task_id
    assert cand.candidate_id == task.candidate_id
    assert cand.candidate_version == task.candidate_version
    assert cand.candidate_fingerprint == task.candidate_fingerprint
    assert cand.candidate_files == task.candidate_files
    assert cand.auto_qa_passed is True
    assert cand.review_status == "awaiting"
    assert cand.spec_version == "v1.0.0"
    assert cand.mock is True
    assert "<html" in cand.preview_index_html.lower()

    check = l3.check_task_candidate(
        pid, task.task_id, CandidateCheckRequest(viewport_width=1280, viewport_height=720)
    )
    assert check.passed is True and check.issues == []
    assert check.candidate_id == task.candidate_id
    assert check.candidate_version == task.candidate_version
    assert check.candidate_fingerprint == task.candidate_fingerprint
    assert check.mock is True
    assert "<html" in check.preview_index_html.lower()

    # [HUM-08] restart/refresh keeps awaiting state, candidate and preview intact
    fresh_l3 = L3Engine(
        settings=settings,
        db=l3.db,
        event_bus=l3.event_bus,
        locks=l3.locks,
        projects=projects,
        llm_client=llm,
        pool=None,
        plugins=l3.plugins,
        l2_engine=l2_engine,
    )
    reloaded = fresh_l3.get_state(pid)
    assert reloaded.tasks[task.task_id].status == "awaiting_manual_review"
    assert reloaded.tasks[task.task_id].candidate_id == task.candidate_id
    assert fresh_l3.get_task_candidate(pid, task.task_id).candidate_id == task.candidate_id

    # [HUM-02][HUM-03] version / fingerprint mismatch fails and changes nothing
    bad_requests = [
        (
            L3ManualReviewRequest(
                approved=True,
                note="x",
                candidate_version=task.candidate_version + 1,
                client_request_id="rv-bad-version",
            ),
            "版本",
        ),
        (
            L3ManualReviewRequest(
                approved=True,
                note="x",
                candidate_fingerprint="deadbeef" * 8,
                client_request_id="rv-bad-fp",
            ),
            "指纹",
        ),
    ]
    for bad_req, label in bad_requests:
        with pytest.raises(WorkbenchError) as exc:
            l3.review_task(pid, task.task_id, bad_req)
        assert exc.value.envelope.code == "VALIDATION_ERROR"
        assert label in exc.value.envelope.meaning
        snap = l3.get_state(pid)
        assert snap.tasks[task.task_id].status == "awaiting_manual_review"
        assert snap.tasks[task.task_id].review_status == "awaiting"
        assert projects.find_decision_by_request(pid, bad_req.client_request_id) is None

    # [HUM-04] reject must carry the human's raw note
    with pytest.raises(WorkbenchError) as exc:
        l3.review_task(
            pid,
            task.task_id,
            L3ManualReviewRequest(approved=False, note="   ", client_request_id="rv-empty-note"),
        )
    assert "退回任务必须填写具体原因" in exc.value.envelope.meaning
    assert l3.get_state(pid).tasks[task.task_id].status == "awaiting_manual_review"
    assert projects.find_decision_by_request(pid, "rv-empty-note") is None

    # [HUM-02][HUM-07] approve binds exact candidate and appends a HumanDecision
    approved = l3.review_task(
        pid,
        task.task_id,
        L3ManualReviewRequest(
            approved=True,
            note="基础切片实物检查通过",
            candidate_version=task.candidate_version,
            candidate_fingerprint=task.candidate_fingerprint,
            actor="测试导演",
            client_request_id="rv-approve-foundation",
        ),
    )
    done_task = approved.tasks[task.task_id]
    assert done_task.status == "merged"
    assert done_task.review_status == "approved"
    assert done_task.approved_candidate_version == task.candidate_version
    assert done_task.approved_candidate_fingerprint == task.candidate_fingerprint

    decisions = projects.list_decisions(pid)
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision.gate == "manual_review" and decision.action == "approved"
    assert decision.target_kind == "task" and decision.target_id == task.task_id
    assert decision.object_version == str(task.candidate_version)
    assert decision.object_fingerprint == task.candidate_fingerprint
    assert decision.spec_version == "v1.0.0"
    assert decision.note == "基础切片实物检查通过"
    assert decision.actor == "测试导演"
    assert decision.client_request_id == "rv-approve-foundation"
    assert decision.created_at != ""
    assert decision.invalidated is False

    # [HUM-04][HUM-05][CON-04][CON-05] auto-merge exactly once with receipt + L2 unlock
    merged_receipts = [r for r in approved.receipts if r.group_id == "grp_foundation" and r.merged]
    assert len(merged_receipts) == 1
    rcpt = merged_receipts[0]
    assert rcpt.merged_candidate_ids == [task.candidate_id]
    assert rcpt.snapshot_version >= 1
    assert rcpt.artifact_version == approved.artifact_version
    assert rcpt.workspace_fingerprint == approved.workspace_fingerprint
    assert rcpt.preview_ready is True
    nodes = _nodes(projects, pid)
    assert nodes["grp_foundation"].status == "merged"
    assert nodes["grp_pilot"].status == "ready"
    _, _, l2_after, _ = projects.load_all(pid)
    assert l2_after.status == "RUNNING"
    assert approved.status == "READY"
    # the merged group's candidate no longer needs to remain "awaiting"
    assert approved.tasks[task.task_id].candidate_version == task.candidate_version

    # [HUM-03][CON-06] idempotent retry of the same client_request_id has no extra effect
    retry = l3.review_task(
        pid,
        task.task_id,
        L3ManualReviewRequest(
            approved=True,
            note="基础切片实物检查通过",
            actor="测试导演",
            client_request_id="rv-approve-foundation",
        ),
    )
    assert retry.artifact_version == approved.artifact_version
    assert len([r for r in retry.receipts if r.group_id == "grp_foundation" and r.merged]) == 1
    assert len(projects.list_decisions(pid)) == 1

    # [HUM-03] another decision on a non-awaiting task fails without state change
    with pytest.raises(WorkbenchError) as exc:
        l3.review_task(
            pid,
            task.task_id,
            L3ManualReviewRequest(approved=True, note="再审", client_request_id="rv-again-new"),
        )
    assert "只有 awaiting_manual_review 状态才能提交人工实物审阅" in exc.value.envelope.meaning
    assert len(projects.list_decisions(pid)) == 1

    # [HUM-03][CON-06] same request id reused for another object is a conflict
    with pytest.raises(WorkbenchError) as exc:
        l3.review_task(
            pid,
            "task_pilot_sys",
            L3ManualReviewRequest(approved=True, client_request_id="rv-approve-foundation"),
        )
    assert exc.value.envelope.code == "IDEMPOTENCY_CONFLICT"


# ---------------------------------------------------------------------------
# HUM-02 / ST-04: approval bound to one candidate version expires on new output
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hum02_st04_review_binding_expires_when_new_candidate_is_produced(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True))
    foundation = l3.get_state(pid).tasks["task_foundation"]
    l3.review_task(
        pid,
        "task_foundation",
        L3ManualReviewRequest(
            approved=True,
            note="基础通过",
            candidate_version=foundation.candidate_version,
            candidate_fingerprint=foundation.candidate_fingerprint,
            client_request_id="rv-foundation-1",
        ),
    )
    pilot_state = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    assert pilot_state.status == "AWAITING_MANUAL_REVIEW"
    assert {t.task_id for t in _awaiting(pilot_state)} == {
        "task_pilot_sys",
        "task_pilot_art",
        "task_pilot_audio",
        "task_pilot_narrative",
    }
    sys_task = pilot_state.tasks["task_pilot_sys"]
    assert sys_task.status == "awaiting_manual_review"

    # [HUM-02] wrong version / fingerprint rejected, state untouched
    with pytest.raises(WorkbenchError) as exc:
        l3.review_task(
            pid,
            "task_pilot_sys",
            L3ManualReviewRequest(
                approved=True,
                note="通过",
                candidate_version=sys_task.candidate_version + 1,
                candidate_fingerprint=sys_task.candidate_fingerprint,
                client_request_id="rv-pilot-sys-wrong-version",
            ),
        )
    assert "版本不匹配" in exc.value.envelope.meaning
    with pytest.raises(WorkbenchError) as exc:
        l3.review_task(
            pid,
            "task_pilot_sys",
            L3ManualReviewRequest(
                approved=True,
                note="通过",
                candidate_version=sys_task.candidate_version,
                candidate_fingerprint="0" * 64,
                client_request_id="rv-pilot-sys-wrong-fp",
            ),
        )
    assert "指纹" in exc.value.envelope.meaning
    assert l3.get_state(pid).tasks["task_pilot_sys"].status == "awaiting_manual_review"
    assert projects.find_decision_by_request(pid, "rv-pilot-sys-wrong-version") is None

    # approve one of four: task passed but group NOT merged, others untouched
    after_one = l3.review_task(
        pid,
        "task_pilot_sys",
        L3ManualReviewRequest(
            approved=True,
            note="核心脚本通过",
            candidate_version=sys_task.candidate_version,
            candidate_fingerprint=sys_task.candidate_fingerprint,
            client_request_id="rv-pilot-sys-1",
        ),
    )
    t_one = after_one.tasks["task_pilot_sys"]
    assert t_one.status == "passed" and t_one.review_status == "approved"
    assert t_one.approved_candidate_version == sys_task.candidate_version
    assert after_one.status == "AWAITING_MANUAL_REVIEW"
    assert _nodes(projects, pid)["grp_pilot"].status != "merged"
    assert not [r for r in after_one.receipts if r.group_id == "grp_pilot" and r.merged]
    for tid in ("task_pilot_art", "task_pilot_audio", "task_pilot_narrative"):
        t = after_one.tasks[tid]
        orig = pilot_state.tasks[tid]
        # [HUM-08] approval only affects the decided object
        assert t.status == "awaiting_manual_review"
        assert t.candidate_id == orig.candidate_id
        assert t.candidate_version == orig.candidate_version
        assert t.candidate_fingerprint == orig.candidate_fingerprint
        assert t.review_status == "awaiting"

    # [ST-04][HUM-04] re-producing candidates expires all old approvals
    redone = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    assert redone.status == "AWAITING_MANUAL_REVIEW"
    t_new = redone.tasks["task_pilot_sys"]
    assert t_new.status == "awaiting_manual_review"
    assert t_new.candidate_version == sys_task.candidate_version + 1
    assert t_new.candidate_id != sys_task.candidate_id
    assert t_new.review_status == "awaiting"
    assert t_new.approved_candidate_version == 0
    assert t_new.approved_candidate_fingerprint == ""
    old_decision = projects.find_decision_by_request(pid, "rv-pilot-sys-1")
    assert old_decision is not None and old_decision.invalidated is True
    # approving against the old version is now rejected
    with pytest.raises(WorkbenchError) as exc:
        l3.review_task(
            pid,
            "task_pilot_sys",
            L3ManualReviewRequest(
                approved=True,
                note="旧候选通过",
                candidate_version=sys_task.candidate_version,
                candidate_fingerprint=sys_task.candidate_fingerprint,
                client_request_id="rv-pilot-sys-stale",
            ),
        )
    assert "版本不匹配" in exc.value.envelope.meaning
    assert projects.find_decision_by_request(pid, "rv-pilot-sys-stale") is None


# ---------------------------------------------------------------------------
# HUM-08: candidate corruption/missing must fail explicitly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hum08_st04_corrupted_or_missing_candidate_fails_explicitly(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    paused = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    task = paused.tasks["task_foundation"]
    cand_dir = Path(task.candidate_dir)

    # tamper a candidate file (still exists, hash no longer matches)
    (cand_dir / "index.html").write_text(
        "<!doctype html><html><body>tampered</body></html>", encoding="utf-8"
    )
    check = l3.check_task_candidate(pid, "task_foundation", CandidateCheckRequest())
    assert check.passed is False
    assert check.issues
    assert any(
        ("指纹" in i) or ("损坏" in i) or ("不一致" in i) for i in check.issues
    ), check.issues
    assert check.mock is True

    with pytest.raises(WorkbenchError) as exc:
        l3.get_task_candidate(pid, "task_foundation")
    assert "候选" in exc.value.envelope.meaning
    assert "重新产出" in exc.value.envelope.meaning
    state = l3.get_state(pid)
    assert state.tasks["task_foundation"].status == "awaiting_manual_review"
    assert state.tasks["task_foundation"].stale is True
    assert state.tasks["task_foundation"].review_status == "stale"

    # approving a stale/corrupt candidate fails and changes nothing
    with pytest.raises(WorkbenchError) as exc:
        l3.review_task(
            pid,
            "task_foundation",
            L3ManualReviewRequest(
                approved=True,
                note="试图通过",
                candidate_version=task.candidate_version,
                candidate_fingerprint=task.candidate_fingerprint,
                client_request_id="rv-corrupt-approve",
            ),
        )
    assert "候选" in exc.value.envelope.meaning
    assert projects.find_decision_by_request(pid, "rv-corrupt-approve") is None
    assert l3.get_state(pid).tasks["task_foundation"].status == "awaiting_manual_review"
    check2 = l3.check_task_candidate(pid, "task_foundation", CandidateCheckRequest())
    assert check2.passed is False and any("失效" in i for i in check2.issues), check2.issues

    # missing physical candidate directory
    shutil.rmtree(cand_dir.parent)
    with pytest.raises(WorkbenchError) as exc:
        l3.get_task_candidate(pid, "task_foundation")
    assert "候选" in exc.value.envelope.meaning
    assert "重新产出" in exc.value.envelope.meaning
    check3 = l3.check_task_candidate(pid, "task_foundation", CandidateCheckRequest())
    assert check3.passed is False and check3.issues

    # a task record that was never produced yet fails explicitly
    with pytest.raises(WorkbenchError) as exc:
        l3.get_task_candidate(pid, "task_pilot_sys")
    assert ("尚未产出" in exc.value.envelope.meaning) or ("未找到任务记录" in exc.value.envelope.meaning)
    # unknown task
    with pytest.raises(WorkbenchError) as exc:
        l3.check_task_candidate(pid, "no_such_task", CandidateCheckRequest())
    assert "未找到任务记录" in exc.value.envelope.meaning


# ---------------------------------------------------------------------------
# HUM-04/HUM-05/CON-04/CON-05: all-approved auto merge once; reject blocks partial
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hum04_hum05_con04_con05_group_merges_once_after_all_required_approved_and_reject_blocks_partial(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True))
    foundation = l3.get_state(pid).tasks["task_foundation"]
    l3.review_task(
        pid,
        "task_foundation",
        L3ManualReviewRequest(
            approved=True,
            note="基础通过",
            candidate_version=foundation.candidate_version,
            candidate_fingerprint=foundation.candidate_fingerprint,
            client_request_id="rv-f-1",
        ),
    )
    paused = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    assert len(_awaiting(paused)) == 4
    order = ["task_pilot_sys", "task_pilot_art", "task_pilot_audio", "task_pilot_narrative"]
    state = paused

    # approve first 3: each passed, but zero partial merge for the group
    for tid in order[:3]:
        t = state.tasks[tid]
        state = l3.review_task(
            pid,
            tid,
            L3ManualReviewRequest(
                approved=True,
                note=f"{tid} 通过",
                candidate_version=t.candidate_version,
                candidate_fingerprint=t.candidate_fingerprint,
                client_request_id=f"rv-{tid}-a",
            ),
        )
        assert state.tasks[tid].status == "passed"
        assert not [r for r in state.receipts if r.group_id == "grp_pilot" and r.merged]
        assert _nodes(projects, pid)["grp_pilot"].status != "merged"
        assert state.artifact_version == 1  # only foundation merged so far

    last_tid = order[3]
    last = state.tasks[last_tid]
    rejected_note = "文案需要更贴近星核主题，保留现有收集手感"
    state = l3.review_task(
        pid,
        last_tid,
        L3ManualReviewRequest(
            approved=False,
            note=rejected_note,
            candidate_version=last.candidate_version,
            candidate_fingerprint=last.candidate_fingerprint,
            client_request_id="rv-narrative-reject",
        ),
    )
    # [HUM-04] one reject → whole group not merged, no partial release
    assert state.tasks[last_tid].status == "rework"
    assert state.tasks[last_tid].last_feedback == rejected_note
    assert state.tasks[last_tid].review_status == "rejected"
    assert not [r for r in state.receipts if r.group_id == "grp_pilot" and r.merged]
    assert state.artifact_version == 1
    nodes_mid = _nodes(projects, pid)
    assert nodes_mid["grp_pilot"].status != "merged"
    assert nodes_mid["grp_feature"].status != "merged"
    rej_dec = projects.find_decision_by_request(pid, "rv-narrative-reject")
    assert rej_dec is not None and rej_dec.action == "rejected" and rej_dec.note == rejected_note

    # re-running the group regenerates candidates; old approvals must be re-reviewed
    redo = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    assert redo.status == "AWAITING_MANUAL_REVIEW"
    assert redo.tasks[last_tid].rework_count >= 1
    assert redo.tasks[last_tid].last_feedback == rejected_note  # raw human note kept
    for tid in order[:3]:
        old = state.tasks[tid]
        new = redo.tasks[tid]
        assert new.candidate_version == old.candidate_version + 1
        assert new.review_status == "awaiting"
        assert new.approved_candidate_version == 0
        assert new.status == "awaiting_manual_review"

    # all four approved → one merged receipt, snapshot version, downstream ready
    for tid in order:
        t = redo.tasks[tid]
        redo = l3.review_task(
            pid,
            tid,
            L3ManualReviewRequest(
                approved=True,
                note=f"{tid} 二次通过",
                candidate_version=t.candidate_version,
                candidate_fingerprint=t.candidate_fingerprint,
                client_request_id=f"rv-{tid}-b",
            ),
        )
    pilot_receipts = [r for r in redo.receipts if r.group_id == "grp_pilot" and r.merged]
    assert len(pilot_receipts) == 1
    rcpt = pilot_receipts[0]
    assert rcpt.snapshot_version >= 1
    assert rcpt.artifact_version == redo.artifact_version == 2
    assert rcpt.merged_candidate_ids and len(rcpt.merged_candidate_ids) == 4
    assert rcpt.workspace_fingerprint == redo.workspace_fingerprint
    for tid in order:
        t = redo.tasks[tid]
        assert t.status == "merged"
        assert t.review_status == "approved"
        assert t.approved_candidate_version == t.candidate_version
        assert t.approved_candidate_fingerprint == t.candidate_fingerprint
        # [HUM-07] each approval has its own decision with the approved version
        decision = projects.find_decision_by_request(pid, f"rv-{tid}-b")
        assert decision is not None and decision.action == "approved"
        assert decision.object_version == str(t.candidate_version)
        assert decision.object_fingerprint == t.candidate_fingerprint
    nodes_final = _nodes(projects, pid)
    assert nodes_final["grp_pilot"].status == "merged"
    assert nodes_final["grp_feature"].status == "ready"
    assert redo.status == "READY"


# ---------------------------------------------------------------------------
# HUM-06: mock verification is rehearsal only; exact binding required
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hum06_mock_verification_is_rehearsal_only_and_release_requires_exact_binding(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path, execution_mode="mock")
    state = await l3.run_waves(pid, L3RunWaveRequest())
    assert state.final_report is not None
    assert state.final_report.verdict_truth == "mock"
    assert state.final_report.release_ready is True
    assert state.status == "AWAITING_RELEASE_GATE"
    assert state.final_report.spec_version == "v1.0.0"
    _, _, l2_before, _ = projects.load_all(pid)
    assert state.final_report.revision_id == (l2_before.current_revision_id or state.revision_id or "")
    mock_report = state.final_report.model_copy(deep=True)
    # [HUM-08] a task that never produced a candidate must not pretend approvable
    l3_live = l3.get_state(pid)
    saved_task = l3_live.tasks["task_pilot_sys"].model_copy(deep=True)
    t = l3_live.tasks["task_pilot_sys"]
    t.candidate_id = ""
    t.candidate_version = 0
    t.candidate_fingerprint = ""
    t.candidate_files = []
    t.candidate_dir = ""
    t.review_status = "none"
    projects.save_l3(pid, l3_live)
    with pytest.raises(WorkbenchError) as exc:
        l3.get_task_candidate(pid, "task_pilot_sys")
    assert "尚未产出" in exc.value.envelope.meaning
    restored = l3.get_state(pid)
    restored.tasks["task_pilot_sys"] = saved_task
    projects.save_l3(pid, restored)

    good = dict(
        approved=True,
        note="试玩通过",
        artifact_version=state.artifact_version,
        workspace_fingerprint=state.workspace_fingerprint,
        evidence_digest=mock_report.evidence_digest,
        spec_version=mock_report.spec_version,
        actor="测试导演",
        client_request_id="gate-mock-1",
    )
    with pytest.raises(WorkbenchError) as exc:
        l3.gate_release(pid, L3GateReleaseRequest(**good))
    assert exc.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"
    assert ("模拟" in exc.value.envelope.meaning) or ("演练" in exc.value.envelope.meaning)
    after = l3.get_state(pid)
    assert after.status == "AWAITING_RELEASE_GATE" and after.released_at == ""
    assert projects.list_decisions(pid) == []
    _, _, l2_after, _ = projects.load_all(pid)
    assert l2_after.status != "RELEASED"

    # [HUM-02][HUM-06] binding mismatches are rejected without state change
    for field, value in [
        ("artifact_version", state.artifact_version + 9),
        ("workspace_fingerprint", "0" * 64),
        ("evidence_digest", "0" * 64),
        ("spec_version", "v9.9.9"),
    ]:
        bad = dict(good)
        bad[field] = value
        bad["client_request_id"] = f"gate-bad-{field}"
        with pytest.raises(WorkbenchError) as exc:
            l3.gate_release(pid, L3GateReleaseRequest(**bad))
        assert exc.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"
        snap = l3.get_state(pid)
        assert snap.status == "AWAITING_RELEASE_GATE"
        assert projects.list_decisions(pid) == []

    # missing binding fields can never封版
    with pytest.raises(WorkbenchError) as exc:
        l3.gate_release(
            pid,
            L3GateReleaseRequest(
                approved=True, note="只点通过不带对象", client_request_id="gate-missing-binding"
            ),
        )
    assert exc.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"
    assert l3.get_state(pid).status == "AWAITING_RELEASE_GATE"
    assert projects.list_decisions(pid) == []

    # [HUM-06][HUM-07] reject without note fails; with note records decision and reopens rework
    with pytest.raises(WorkbenchError) as exc:
        l3.gate_release(
            pid,
            L3GateReleaseRequest(approved=False, note="", client_request_id="gate-reject-empty"),
        )
    assert exc.value.envelope.code == "VALIDATION_ERROR"
    assert l3.get_state(pid).status == "AWAITING_RELEASE_GATE"

    rejected = l3.gate_release(
        pid,
        L3GateReleaseRequest(
            approved=False,
            note="战斗反馈需要加强",
            rework_group_ids=["grp_feature"],
            actor="测试导演",
            client_request_id="gate-reject-1",
        ),
    )
    assert rejected.status == "READY"
    assert rejected.final_report is None
    _, _, l2_rej, _ = projects.load_all(pid)
    assert l2_rej.status == "RUNNING"
    nodes = {n.node_id: n.status for n in l2_rej.nodes}
    assert nodes["grp_feature"] == "ready"
    rej = projects.find_decision_by_request(pid, "gate-reject-1")
    assert rej is not None
    assert rej.gate == "gate_release" and rej.action == "rejected"
    assert rej.note == "战斗反馈需要加强"
    assert rej.object_version == str(mock_report.artifact_version)
    assert rej.object_fingerprint == state.workspace_fingerprint
    assert rej.spec_version == "v1.0.0"
    assert rej.report_verified_at == mock_report.verified_at


# ---------------------------------------------------------------------------
# HUM-06 / ST-06: release requires current, complete delivery + recorded decision
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hum06_st06_release_only_current_complete_and_decision_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path, execution_mode="mock")
    state = await l3.run_waves(pid, L3RunWaveRequest())
    # simulate a genuinely verified (real engine) final report: only the mock flag is
    # flipped so the rest of the binding stays exactly as generated by the engine.
    row, _, l2, l3s = projects.load_all(pid)
    l3s.final_report.verdict_truth = "real"
    projects.save_l3(pid, l3s)
    monkeypatch.setattr(l3, "_is_mock_project", lambda _row: False)
    state = l3.get_state(pid)
    assert state.final_report is not None
    assert state.final_report.verdict_truth == "real"
    assert state.final_report.spec_version == l2.spec_version

    req_kwargs = dict(
        approved=True,
        note="终验通过封版",
        artifact_version=state.artifact_version,
        workspace_fingerprint=state.workspace_fingerprint,
        evidence_digest=state.final_report.evidence_digest,
        spec_version=state.final_report.spec_version,
        actor="测试导演",
        client_request_id="gate-real-1",
    )

    # [ST-06] incomplete nodes/tasks block release and never half-commit
    _, _, l2_dirty, l3_dirty = projects.load_all(pid)
    next(n for n in l2_dirty.nodes if n.node_id == "grp_feature").status = "dirty"
    l3_dirty.tasks["task_pilot_art"].status = "rework"
    projects.save_l2_l3_transaction(pid, l2_dirty, l3_dirty)
    with pytest.raises(WorkbenchError) as exc:
        l3.gate_release(pid, L3GateReleaseRequest(**req_kwargs))
    assert exc.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"
    assert l3.get_state(pid).status != "RELEASED"
    assert projects.list_decisions(pid) == []
    _, _, l2_still, _ = projects.load_all(pid)
    assert l2_still.status != "RELEASED"

    # restore a complete, current delivery
    _, _, l2_ok, l3_ok = projects.load_all(pid)
    next(n for n in l2_ok.nodes if n.node_id == "grp_feature").status = "merged"
    l3_ok.tasks["task_pilot_art"].status = "merged"
    l2_ok.status = "AWAITING_RELEASE"
    projects.save_l2_l3_transaction(pid, l2_ok, l3_ok)

    released = l3.gate_release(pid, L3GateReleaseRequest(**req_kwargs))
    assert released.status == "RELEASED"
    assert released.released_at != ""
    assert released.released_artifact_version == state.artifact_version
    assert released.released_workspace_fingerprint == state.workspace_fingerprint
    assert released.released_evidence_digest == state.final_report.evidence_digest
    assert released.release_note == "终验通过封版"
    _, _, l2_rel, _ = projects.load_all(pid)
    assert l2_rel.status == "RELEASED"  # [CON-05] one logical commit with L3
    decisions = projects.list_decisions(pid)
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision.gate == "gate_release" and decision.action == "released"
    assert decision.target_kind == "release" and decision.target_id == pid
    assert decision.object_version == str(state.artifact_version)
    assert decision.object_fingerprint == state.workspace_fingerprint
    assert decision.spec_version == state.final_report.spec_version
    assert decision.report_verified_at == state.final_report.verified_at
    assert decision.note == "终验通过封版" and decision.actor == "测试导演"

    # [HUM-03][CON-06] retry same request id is idempotent
    again = l3.gate_release(pid, L3GateReleaseRequest(**req_kwargs))
    assert again.status == "RELEASED"
    assert len(projects.list_decisions(pid)) == 1
    # further decisions refused after release
    with pytest.raises(WorkbenchError) as exc:
        l3.gate_release(
            pid,
            L3GateReleaseRequest(approved=False, note="反悔", client_request_id="gate-real-2"),
        )
    assert "已正式封版" in exc.value.envelope.meaning


# ---------------------------------------------------------------------------
# CON-02: long operations persist jobs; failures recorded with error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_con02_long_operations_record_jobs_and_failures(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True))
    wave_jobs = [
        j
        for j in projects.list_jobs(pid)
        if j["layer"] == "l3" and j["operation"] == "L3 波次隔离执行与原子合流"
    ]
    assert wave_jobs and wave_jobs[-1]["status"] == "completed"
    assert wave_jobs[-1]["result_summary"] and wave_jobs[-1]["finished_at"]

    # failed review_task job carries error and is not left running
    with pytest.raises(WorkbenchError):
        l3.review_task(
            pid,
            "task_not_exists",
            L3ManualReviewRequest(approved=True, client_request_id="rv-missing-job"),
        )
    review_jobs = [
        j
        for j in projects.list_jobs(pid)
        if j["layer"] == "l3" and j["operation"] == "L3 任务人工实物复核"
    ]
    failed_review = [j for j in review_jobs if j["status"] == "failed"]
    assert failed_review and failed_review[-1]["error"] and failed_review[-1]["finished_at"]

    # failed gate release job recorded
    with pytest.raises(WorkbenchError):
        l3.gate_release(
            pid,
            L3GateReleaseRequest(
                approved=True, note="未终验不能封版", client_request_id="gate-no-verify"
            ),
        )
    gate_jobs = [
        j
        for j in projects.list_jobs(pid)
        if j["layer"] == "l3" and j["operation"] == "门禁 4 封版决定"
    ]
    assert gate_jobs and gate_jobs[-1]["status"] == "failed" and gate_jobs[-1]["error"]

    # successful approval job completed
    task = l3.get_state(pid).tasks["task_foundation"]
    l3.review_task(
        pid,
        "task_foundation",
        L3ManualReviewRequest(
            approved=True,
            note="基础通过",
            candidate_version=task.candidate_version,
            candidate_fingerprint=task.candidate_fingerprint,
            client_request_id="rv-job-ok",
        ),
    )
    ok_jobs = [
        j
        for j in projects.list_jobs(pid)
        if j["layer"] == "l3"
        and j["operation"] == "L3 任务人工实物复核"
        and j["status"] == "completed"
    ]
    assert ok_jobs

    # run the remaining non-strict waves through final verification
    state = await l3.run_waves(pid, L3RunWaveRequest(client_request_id="wave-final-run"))
    assert state.final_report is not None
    await l3.run_final_verify(pid)
    verify_jobs = [
        j
        for j in projects.list_jobs(pid)
        if j["layer"] == "l3" and j["operation"] == "L3 总终验与无头真实运行硬门"
    ]
    assert verify_jobs and verify_jobs[-1]["status"] == "completed"

    # [CON-06] retrying the same run_waves client_request_id does not re-run
    receipts_before = len(state.receipts)
    again = await l3.run_waves(pid, L3RunWaveRequest(client_request_id="wave-final-run"))
    assert len(again.receipts) == receipts_before
    assert again.artifact_version == state.artifact_version

    # rerun the pilot group so task_pilot_sys has a second history version to roll back from
    rerun_state = await l3.rerun_group(
        pid,
        "grp_pilot",
        L3RerunGroupRequest(
            feedback="整体打磨一版", actor="测试导演", client_request_id="rerun-before-rollback"
        ),
    )
    assert rerun_state.tasks["task_pilot_sys"].current_version == 2

    # rollback jobs: failed and completed both recorded
    with pytest.raises(WorkbenchError):
        l3.rollback_task(
            pid,
            "task_pilot_sys",
            L3RollbackTaskRequest(version=99, note="不存在版本", client_request_id="rb-bad"),
        )
    rb_jobs = [
        j
        for j in projects.list_jobs(pid)
        if j["layer"] == "l3" and j["operation"] == "任务版本回滚"
    ]
    assert rb_jobs and rb_jobs[-1]["status"] == "failed" and rb_jobs[-1]["error"]

    rolled = l3.rollback_task(
        pid,
        "task_pilot_sys",
        L3RollbackTaskRequest(
            version=1, note="回滚到初版核对", actor="测试导演", client_request_id="rb-v1"
        ),
    )
    assert rolled.tasks["task_pilot_sys"].current_version == 1
    assert rolled.final_report is None  # old final verification invalidated
    rb_decision = projects.find_decision_by_request(pid, "rb-v1")
    assert rb_decision is not None
    assert rb_decision.gate == "rollback" and rb_decision.action == "rolled_back"
    assert rb_decision.object_version == "v1"
    rb_ok = [
        j
        for j in projects.list_jobs(pid)
        if j["layer"] == "l3"
        and j["operation"] == "任务版本回滚"
        and j["status"] == "completed"
    ]
    assert rb_ok


# ---------------------------------------------------------------------------
# CON-07 / CON-08 / ST-08: interrupted state must reconcile and recover explicitly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_con07_con08_st08_reconcile_interrupted_and_apply_recovery_actions(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    state = await l3.run_waves(pid, L3RunWaveRequest())
    workspace = settings.workspaces_dir / pid
    baseline_tree = _tree_content(workspace)
    baseline_version = state.artifact_version
    baseline_fp = state.workspace_fingerprint
    receipts_baseline = len(state.receipts)

    # [CON-07][ST-08] simulate abnormal exit: running job without executor,
    # L3 marked RUNNING, leftover temp sandbox dir
    _, _, l2_x, l3_x = projects.load_all(pid)
    l3_x.status = "RUNNING"
    l3_x.tasks["task_pilot_art"].status = "running"
    projects.save_l3(pid, l3_x)
    projects.start_job(
        project_id=pid,
        layer="l3",
        operation="L3 波次隔离执行与原子合流",
        actor="L3 执行流水线",
        target="sim",
        current_step="正在生产 task_pilot_art",
    )
    leftover = settings.sandboxes_dir / pid / "grp_pilot_leftover"
    leftover.mkdir(parents=True, exist_ok=True)
    (leftover / "junk.txt").write_text("leftover", encoding="utf-8")

    # refresh get_state reconciles: no fake RUNNING, explicit incomplete step
    reconciled = l3.get_state(pid)
    assert reconciled.status == "BLOCKED"
    assert reconciled.status != "RUNNING"
    assert reconciled.recovery is not None
    rec = reconciled.recovery
    assert rec.status == "interrupted"
    assert rec.requires_human_choice is True
    assert set(rec.options) >= {"reverify", "rerun"}
    assert rec.incomplete_step != ""
    assert rec.kept_artifact_version == baseline_version
    assert rec.kept_workspace_fingerprint == baseline_fp
    assert rec.preserved
    assert not leftover.exists()
    assert reconciled.tasks["task_pilot_art"].status in ("pending", "blocked")
    assert reconciled.tasks["task_pilot_art"].status != "running"
    sim_job = [
        j
        for j in projects.list_jobs(pid)
        if j["operation"] == "L3 波次隔离执行与原子合流" and j["target"] == "sim"
    ]
    assert sim_job and sim_job[-1]["status"] != "running"

    # [CON-07] no auto-advance before the human chooses a recovery action
    with pytest.raises(WorkbenchError) as exc:
        await l3.run_waves(pid, L3RunWaveRequest())
    assert exc.value.envelope.code == "L3_RECOVERY_REQUIRED"
    assert l3.get_state(pid).recovery is not None
    assert l3.get_state(pid).recovery.status == "interrupted"

    # [CON-07][CON-08] reverify fails explicitly on tampered workspace, keeps last good refs
    index_path = workspace / "index.html"
    original_index = index_path.read_bytes()
    index_path.write_text(
        "<!doctype html><html><body>tampered after crash</body></html>", encoding="utf-8"
    )
    with pytest.raises(WorkbenchError) as exc:
        l3.apply_recovery_action(pid, RecoveryActionRequest(action="reverify", note="重新核对"))
    assert exc.value.envelope.code == "L3_RECOVERY_REQUIRED"
    after_fail = l3.get_state(pid)
    assert after_fail.status == "BLOCKED"
    assert after_fail.recovery is not None
    assert after_fail.recovery.status == "interrupted"
    assert after_fail.recovery.requires_human_choice is True
    assert after_fail.recovery.attempts and after_fail.recovery.attempts[-1]["ok"] is False
    assert after_fail.recovery.kept_artifact_version == baseline_version

    # restore the last complete version content, then reverify succeeds
    index_path.write_bytes(original_index)
    recovered = l3.apply_recovery_action(pid, RecoveryActionRequest(action="reverify", note="恢复核对"))
    assert recovered.recovery is not None
    assert recovered.recovery.status == "recovered"
    assert recovered.recovery.resolved_action == "reverify"
    assert recovered.recovery.resolved_at != ""
    assert recovered.recovery.requires_human_choice is False
    assert recovered.recovery.attempts[-1]["ok"] is True
    assert recovered.status != "RUNNING" and recovered.status != "BLOCKED"
    assert _tree_content(workspace) == baseline_tree
    assert recovered.artifact_version == baseline_version
    assert len(recovered.receipts) == receipts_baseline

    # no pending recovery item → explicit error, nothing changed
    with pytest.raises(WorkbenchError) as exc:
        l3.apply_recovery_action(pid, RecoveryActionRequest(action="rerun"))
    assert "没有待处理" in exc.value.envelope.meaning

    # invalid action is rejected by model validation
    with pytest.raises(ValidationError):
        RecoveryActionRequest(action="delete_everything")  # type: ignore[arg-type]

    # [CON-07][CON-08] rerun path: re-queue safely without repeating receipts/decisions
    _, _, _, l3_y = projects.load_all(pid)
    l3_y.status = "RUNNING"
    projects.save_l3(pid, l3_y)
    projects.start_job(
        project_id=pid,
        layer="l3",
        operation="L3 定向返工 · grp_pilot",
        actor="L3 返工执行器",
        target="sim-rerun",
        current_step="返工中",
    )
    reconciled2 = l3.get_state(pid)
    assert reconciled2.status == "BLOCKED"
    assert reconciled2.recovery is not None and reconciled2.recovery.status == "interrupted"
    rerun_state = l3.apply_recovery_action(pid, RecoveryActionRequest(action="rerun", note="安全重试"))
    assert rerun_state.recovery is not None
    assert rerun_state.recovery.status == "recovered"
    assert rerun_state.recovery.resolved_action == "rerun"
    assert rerun_state.status != "RUNNING" and rerun_state.status != "BLOCKED"
    assert rerun_state.artifact_version == baseline_version
    assert len(rerun_state.receipts) == receipts_baseline
    assert _tree_content(workspace) == baseline_tree


# ---------------------------------------------------------------------------
# TWK-04/05/06/07/08: targeted micro tweak scope, once, traceable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_twk04_05_06_07_08_micro_tweak_only_target_scope_once_and_traceable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    state = await l3.run_waves(pid, L3RunWaveRequest())
    workspace = settings.workspaces_dir / pid
    _, _, l2, l3s = projects.load_all(pid)
    pilot_before = {
        tid: t.model_copy(deep=True) for tid, t in l3s.tasks.items() if t.group_id == "grp_pilot"
    }
    files = {
        "hero_sprite": workspace / "assets/svg/hero_sprite.svg",
        "target_orb": workspace / "assets/svg/target_orb.svg",
        "hazard_spike": workspace / "assets/svg/hazard_spike.svg",
        "core_game": workspace / "src/modules/core_game.js",
        "narrative": workspace / "data/narrative/pilot_copy.json",
    }
    audio_files = sorted((workspace / "assets/audio").glob("*.wav"))
    assert files["hero_sprite"].is_file() and audio_files
    before_bytes = {k: p.read_bytes() for k, p in files.items()}
    audio_before = {p.name: p.read_bytes() for p in audio_files}

    raw = "只把主角精灵改成金色主题色，保留星核收集手感与尖刺碰撞逻辑，不要改动音效和文案"
    pilot_node = next(n for n in l2.nodes if n.node_id == "grp_pilot")
    pilot_node.status = "ready"
    pilot_node.execution_mode = "micro_tweak"
    pilot_node.open_tweak_order_id = "twk_order_1"
    order = MicroTweakOrder(
        order_id="twk_order_1",
        project_id=pid,
        group_id="grp_pilot",
        requirement_id="twk_req_1",
        raw_requirement=raw,
        spec_version=l2.spec_version,
        revision_id=l2.current_revision_id or "",
        snapshot_version=l3s.artifact_version,
        snapshot_fingerprint=l3s.workspace_fingerprint,
        target_disciplines=["art"],
        target_asset_ids=["hero_sprite"],
        target_files=["assets/svg/hero_sprite.svg"],
        actor="测试导演",
    )
    l2.micro_tweak_orders.append(order)
    l2.status = "RUNNING"
    projects.save_l2(pid, l2)

    captured: list[dict[str, Any]] = []
    original = l3._produce_single_task

    async def spy(**kwargs: Any) -> Any:
        captured.append(kwargs)
        return await original(**kwargs)

    monkeypatch.setattr(l3, "_produce_single_task", spy)

    pkg = l2_engine.build_wave_task_package(pid, "grp_pilot")
    row = l3.db.get_project_row(pid)
    new_state, receipt, paused = await l3._execute_group_package(
        project_id=pid,
        row=row,
        pkg=pkg,
        require_manual_review=False,
        feedback_override="",
        target_disciplines=[],
        force_rework=False,
    )
    assert paused is False and receipt.merged is True
    await l3._ingest_receipt(pid, receipt)

    # [TWK-04] only the target discipline task is called
    assert [kw["spec"].task_id for kw in captured] == ["task_pilot_art"]
    assert {kw["spec"].discipline for kw in captured} == {"art"}
    # [TWK-06] the raw human requirement reaches the target production call verbatim
    assert captured[0]["attempt_feedback"] == raw

    # [TWK-05] only hero_sprite is re-synthesized; same file / other assets unchanged
    assert files["hero_sprite"].read_bytes() != before_bytes["hero_sprite"]
    assert files["target_orb"].read_bytes() == before_bytes["target_orb"]
    assert files["hazard_spike"].read_bytes() == before_bytes["hazard_spike"]
    assert files["core_game"].read_bytes() == before_bytes["core_game"]
    assert files["narrative"].read_bytes() == before_bytes["narrative"]
    assert {p.name: p.read_bytes() for p in sorted((workspace / "assets/audio").glob("*.wav"))} == audio_before

    # [TWK-04] non-target discipline tasks keep status/version/cost/files untouched
    _, _, l2_after, l3_after = projects.load_all(pid)
    for tid in ("task_pilot_sys", "task_pilot_audio", "task_pilot_narrative"):
        b = pilot_before[tid]
        a = l3_after.tasks[tid]
        assert a.current_version == b.current_version
        assert a.rework_count == b.rework_count
        assert a.status == b.status == "merged"
        assert a.files_written == b.files_written
        assert a.model_used == b.model_used
        assert a.candidate_version == b.candidate_version
    assert (
        l3_after.tasks["task_pilot_art"].current_version
        == pilot_before["task_pilot_art"].current_version + 1
    )
    assert l3_after.tasks["task_pilot_art"].status == "merged"

    # [TWK-08] receipt is traceable: raw order id, actual changed files, task versions
    assert [f for f in receipt.produced_files if f != "index.html"] == ["assets/svg/hero_sprite.svg"]
    assert receipt.micro_tweak_order_ids == ["twk_order_1"]
    assert (
        receipt.task_versions.get("task_pilot_art")
        == l3_after.tasks["task_pilot_art"].current_version
    )
    # [TWK-05/08] the targeted merge persisted a new task-level candidate snapshot,
    # and the receipt points at exactly that candidate (traceable, previewable).
    art_after = l3_after.tasks["task_pilot_art"]
    art_before = pilot_before["task_pilot_art"]
    assert art_after.candidate_id and art_after.candidate_id != art_before.candidate_id
    assert art_after.candidate_version == art_before.candidate_version + 1
    assert art_after.candidate_fingerprint != art_before.candidate_fingerprint
    assert receipt.merged_candidate_ids == [art_after.candidate_id]
    cand_view = l3.get_task_candidate(pid, "task_pilot_art")
    assert cand_view.candidate_id == art_after.candidate_id
    assert cand_view.candidate_fingerprint == art_after.candidate_fingerprint
    check_view = l3.check_task_candidate(pid, "task_pilot_art", CandidateCheckRequest())
    assert check_view.passed is True
    assert check_view.candidate_id == art_after.candidate_id

    # [TWK-07] old scoped order takes effect once and does not stick to newer versions
    node_after = next(n for n in l2_after.nodes if n.node_id == "grp_pilot")
    assert node_after.open_tweak_order_id == ""
    assert node_after.execution_mode == "standard"
    node_after.open_tweak_order_id = "twk_order_1"  # stale order id re-attached after merge
    projects.save_l2(pid, l2_after)
    captured.clear()
    state2 = await l3.rerun_group(
        pid,
        "grp_pilot",
        L3RerunGroupRequest(
            feedback="整体再打磨一次", actor="测试导演", client_request_id="rerun-general-1"
        ),
    )
    assert {kw["spec"].discipline for kw in captured} == {"art", "audio", "narrative", "system"}
    art_calls = [kw for kw in captured if kw["spec"].task_id == "task_pilot_art"]
    assert art_calls and art_calls[0]["spec"].asset_ids == [
        "hero_sprite",
        "target_orb",
        "hazard_spike",
    ]

    # [TWK-07][CON-06] duplicate submission with same client_request_id is idempotent
    receipts_before = len(state2.receipts)
    version_before = state2.artifact_version
    state3 = await l3.rerun_group(
        pid,
        "grp_pilot",
        L3RerunGroupRequest(
            feedback="整体再打磨一次", actor="测试导演", client_request_id="rerun-general-1"
        ),
    )
    assert len(state3.receipts) == receipts_before
    assert state3.artifact_version == version_before


# ---------------------------------------------------------------------------
# TWK-06 / TWK-08 / REV-06: final report carries requirement coverage & tweak results
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_twk06_twk08_rev06_final_report_fills_tweak_results_and_requirement_coverage(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    state = await l3.run_waves(pid, L3RunWaveRequest())
    assert state.final_report is not None
    base_report = state.final_report
    # [REV-06] without any human tweak the coverage still traces every slice/task requirement
    assert base_report.tweak_results == []
    assert base_report.requirement_coverage, "终验报告必须产出验收要求覆盖明细"
    assert all(
        isinstance(item, dict) and all(isinstance(v, str) for v in item.values())
        for item in base_report.requirement_coverage
    )
    assert any(item.get("source") == "slice" for item in base_report.requirement_coverage)
    assert any(
        str(item.get("source", "")).startswith("task:")
        for item in base_report.requirement_coverage
    )

    _, _, l2, l3s = projects.load_all(pid)
    raw = "只把主角精灵改成金色主题色，保留星核收集手感"
    l2.micro_tweak_orders.append(
        MicroTweakOrder(
            order_id="twk_order_report",
            project_id=pid,
            group_id="grp_pilot",
            requirement_id="twk_req_report",
            raw_requirement=raw,
            spec_version=l2.spec_version,
            revision_id=l2.current_revision_id or "",
            snapshot_version=l3s.artifact_version,
            snapshot_fingerprint=l3s.workspace_fingerprint,
            target_disciplines=["art"],
            target_asset_ids=["hero_sprite"],
            status="applied",
            result_classification="changed_in_scope",
            resulting_candidate_id="cand_report_1",
            resulting_candidate_fingerprint="f" * 64,
            result_summary="hero_sprite 已按金色主题重合成",
            completed_at="2026-01-01T00:00:00Z",
            actor="测试导演",
        )
    )
    projects.save_l2(pid, l2)

    final = await l3.run_final_verify(pid)
    report = final.final_report
    assert report is not None
    assert "twk_order_report" in report.micro_tweak_order_ids
    # [TWK-08] applied tweak order appears in the report with its raw human requirement
    assert any(
        item.get("order_id") == "twk_order_report" and item.get("raw_requirement") == raw
        for item in report.tweak_results
    )
    # [TWK-06] requirement coverage records the original tweak requirement and its candidate
    twk_cov = [
        item for item in report.requirement_coverage if item.get("order_id") == "twk_order_report"
    ]
    assert len(twk_cov) == 1
    assert twk_cov[0]["requirement"] == raw
    assert twk_cov[0]["coverage"] == "covered"
    assert twk_cov[0]["candidate_id"] == "cand_report_1"


@pytest.mark.asyncio
async def test_hum03_st08_run_waves_fails_loudly_when_l2_awaits_adjudication(
    tmp_path: Path,
) -> None:
    """[HUM-03][ST-08] L2 待裁决时点“运行波次”必须给出明确中文指引，不能静默成功。"""
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    _, _, l2, l3_before = projects.load_all(pid)
    l2.status = "AWAITING_ADJUDICATION"
    projects.save_l2(pid, l2)
    l3_before.status = "BLOCKED"
    projects.save_l3(pid, l3_before)
    jobs_before = len(projects.list_jobs(pid))

    with pytest.raises(WorkbenchError) as exc:
        await l3.run_waves(pid, L3RunWaveRequest())
    assert exc.value.envelope.code == "L2_ADJUDICATION_REQUIRED"
    assert "紧急裁决" in exc.value.envelope.meaning
    assert "拍板" in exc.value.envelope.meaning
    # 失败路径不得留下假运行态/新作业
    _, _, _, after = projects.load_all(pid)
    assert after.status == "BLOCKED"
    assert after.status != "RUNNING"
    assert len(projects.list_jobs(pid)) == jobs_before

    # L2 PAUSED 保持安静返回（不推进、不报错）
    l2.status = "PAUSED"
    projects.save_l2(pid, l2)
    paused = await l3.run_waves(pid, L3RunWaveRequest())
    assert paused.status == "BLOCKED"


def test_audio_contract_prompt_never_names_unregistered_audio_ids() -> None:
    """[TWK-06][HUM-08] 生成提示只能点名本切片已登记的音频ID。

    复现真实阻断：共享提示模板无条件写入“失败音用 sfx_fail / 低语用
    vo_keeper_whisper / 辅助光弹用 sfx_auto_*”，而本项目音频契约里并没有这些ID，
    模型照做后又被音频契约硬门判违规，导致返工重试反复失败。
    """
    from types import SimpleNamespace

    from app.models.l2 import AudioAssetContractItem
    from app.services.l3_engine import _format_audio_contract_prompt_clean

    pkg = SimpleNamespace(
        audio_contract=[
            AudioAssetContractItem(asset_id="sfx_hit", kind="sfx", label="命中音效"),
            AudioAssetContractItem(asset_id="amb_night_sea", kind="bgm", label="夜海环境音"),
        ],
        tasks=[],
    )
    section = _format_audio_contract_prompt_clean(pkg)
    # 已登记ID必须保留
    assert "sfx_hit" in section
    assert "amb_night_sea" in section
    # 不得点名任何未登记的音频ID（它们是以前三次返工失败的直接原因）
    assert "vo_keeper_whisper" not in section
    assert "sfx_fail" not in section
    assert "sfx_auto_shot" not in section
    assert "sfx_auto_hit" not in section
    assert "sfx_auto_slow" not in section
    # 必须给出可执行的正当指引
    assert "不得虚构新ID" in section

    # 若契约确实登记了派生辅助音效，则允许点名它们
    pkg_with_derived = SimpleNamespace(
        audio_contract=[
            AudioAssetContractItem(asset_id="sfx_hit", kind="sfx", label="命中音效"),
            AudioAssetContractItem(
                asset_id="sfx_auto_shot", kind="sfx", label="辅助光弹发射音效", derived=True
            ),
        ],
        tasks=[],
    )
    section2 = _format_audio_contract_prompt_clean(pkg_with_derived)
    assert "sfx_auto_shot" in section2
    assert "sfx_auto_hit" not in section2

    # 空契约：明确禁止编造任何音频ID
    empty = _format_audio_contract_prompt_clean(SimpleNamespace(audio_contract=[], tasks=[]))
    assert "不得引用或自行编造" in empty

    # 独立QA的系统提示也不能残留任何未登记/固定示例音频ID
    # （回归：此前 QA 系统提示仍写死“包括辅助音效 sfx_auto_shot/sfx_auto_hit/sfx_auto_slow”）
    import inspect

    from app.services.l3_engine import L3Engine

    qa_source = inspect.getsource(L3Engine._run_single_independent_qa)
    for hardcoded in (
        "sfx_auto_shot",
        "sfx_auto_hit",
        "sfx_auto_slow",
        "sfx_fail",
        "vo_keeper_whisper",
    ):
        assert hardcoded not in qa_source


# ---------------------------------------------------------------------------
# 音频资产登记一致性（避免后续切片重复写出未登记的 WAV 导致 manifest 路径不一致）
# ---------------------------------------------------------------------------


def test_audio_producer_reuses_registered_assets_and_registers_only_missing_ids(
    tmp_path: Path,
) -> None:
    import json
    from types import SimpleNamespace

    from app.models.l2 import AudioAssetContractItem
    from app.models.l3 import TaskExecutionRecord

    sandbox = tmp_path / "sandbox"
    old_wav_rel = "assets/audio/old/a01-sfx_hit.wav"
    new_wav_rel = "assets/audio/new/a02-sfx_new_dim.wav"
    old_wav = sandbox / old_wav_rel
    old_wav.parent.mkdir(parents=True, exist_ok=True)
    old_wav.write_bytes(b"OLD-REGISTERED-WAV")
    manifest = {
        "version": "1.0",
        "assets": {
            "sfx_hit": {
                "asset_id": "sfx_hit",
                "path": old_wav_rel,
                "kind": "wav",
                "label": "旧命中",
            }
        },
    }
    (sandbox / "asset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    contract = [
        AudioAssetContractItem(asset_id="sfx_hit", label="命中"),
        AudioAssetContractItem(asset_id="sfx_new_dim", label="新音效"),
    ]
    pkg = SimpleNamespace(
        audio_contract=contract,
        tasks=[],
        group_id="grp_next",
        audio_contract_items=contract,
        write_scopes=["assets/audio/new/*.wav"],
    )
    spec = SimpleNamespace(
        task_id="t_audio",
        asset_ids=["sfx_hit", "sfx_new_dim"],
        write_scopes=[
            "assets/audio/new/a01-sfx_hit.wav",
            "assets/audio/new/a02-sfx_new_dim.wav",
        ],
    )
    engine = object.__new__(L3Engine)
    rec = TaskExecutionRecord(
        task_id="t_audio", group_id="grp_next", discipline="audio", title="音频"
    )

    engine._produce_audio_assets(sandbox, pkg, spec, rec)

    after = json.loads((sandbox / "asset_manifest.json").read_text(encoding="utf-8"))
    # 已登记且实物存在的音频沿用既有权威路径，不复制重复文件
    assert after["assets"]["sfx_hit"]["path"] == old_wav_rel
    assert old_wav.read_bytes() == b"OLD-REGISTERED-WAV"
    assert not (sandbox / "assets/audio/new/a01-sfx_hit.wav").exists()
    # 只有缺失/未登记的音频按本切片写域产出并登记
    assert after["assets"]["sfx_new_dim"]["path"] == new_wav_rel
    assert (sandbox / new_wav_rel).is_file()
    assert rec.files_written == [new_wav_rel]

    # 复用登记后的机械门：音频契约闭合，且本次变更文件没有未登记的 WAV
    changed = [*rec.files_written, "asset_manifest.json"]
    checks = engine._run_mechanical_checks(
        sandbox_dir=sandbox,
        changed_files=changed,
        pkg=pkg,
        platform_paths=["asset_manifest.json"],
        execution_mode="real",
    )
    audio_check = next(c for c in checks if c.name == "audio_asset_contract")
    assert audio_check.passed is True, audio_check.detail


def test_audio_contract_mechanical_gate_rejects_duplicate_unregistered_audio_paths(
    tmp_path: Path,
) -> None:
    """[命名契约] 同一音频 ID 被重新写到另一个未登记路径时，机械门必须拦截。

    回归：音频任务拿到本切片新写域后，曾把已登记音频在每个切片重复合成到
    新目录，manifest 仍指向旧路径，导致 QA 判定“登记路径与实际产出不一致”。
    """
    import json
    from types import SimpleNamespace

    from app.models.l2 import AudioAssetContractItem
    from app.services.l3_engine import _synthesize_asset_wav

    sandbox = tmp_path / "sandbox"
    old_rel = "assets/audio/old/a01-sfx_hit.wav"
    new_rel = "assets/audio/new/a01-sfx_hit.wav"
    (sandbox / old_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / old_rel).write_bytes(_synthesize_asset_wav("sfx_hit"))
    manifest = {
        "version": "1.0",
        "assets": {
            "sfx_hit": {
                "asset_id": "sfx_hit",
                "path": old_rel,
                "kind": "wav",
                "label": "命中",
            }
        },
    }
    (sandbox / "asset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    # 模拟旧行为：同一 ID 被复制到本切片新写域，但 manifest 仍指向旧路径
    (sandbox / new_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / new_rel).write_bytes(_synthesize_asset_wav("sfx_hit"))
    pkg = SimpleNamespace(
        write_scopes=["assets/audio/new/*.wav"],
        tasks=[],
        audio_contract=[AudioAssetContractItem(asset_id="sfx_hit", label="命中")],
    )
    engine = object.__new__(L3Engine)
    checks = engine._run_mechanical_checks(
        sandbox_dir=sandbox,
        changed_files=[new_rel, "asset_manifest.json"],
        pkg=pkg,
        platform_paths=["asset_manifest.json"],
        execution_mode="real",
    )
    audio_check = next(c for c in checks if c.name == "audio_asset_contract")
    assert audio_check.passed is False
    assert new_rel in audio_check.detail and "未在 asset_manifest.json 登记" in audio_check.detail


def test_mechanical_gate_enforces_engine_plugin_code_convention(tmp_path: Path) -> None:
    """[插件契约] classic_global 引擎禁止 ES Module 顶层 import/export。"""
    sandbox = tmp_path / "sandbox"
    rel = "src/modules/demo/sr-001.js"
    target = sandbox / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    pkg = SimpleNamespace(
        write_scopes=["src/modules/demo/*.js"],
        tasks=[],
        audio_contract=[],
        module_format="classic_global",
        code_convention="",
    )
    engine = object.__new__(L3Engine)
    target.write_text("export const AUDIO_ASSETS = {};\n", encoding="utf-8")
    checks = engine._run_mechanical_checks(
        sandbox_dir=sandbox,
        changed_files=[rel],
        pkg=pkg,
        platform_paths=[],
        execution_mode="real",
    )
    conv = next(c for c in checks if c.name == "plugin_code_convention")
    assert conv.passed is False
    assert rel in conv.detail and "ES Module" in conv.detail

    target.write_text(
        "(function (global) { 'use strict'; global.init_demo = function () {}; "
        "window.GAMECRAFT_REGISTER_MODULE({ module_id: 'demo', "
        "init: function () {}, update: function () {}, render: function () {} }); "
        "})(window);\n",
        encoding="utf-8",
    )
    checks_ok = engine._run_mechanical_checks(
        sandbox_dir=sandbox,
        changed_files=[rel],
        pkg=pkg,
        platform_paths=[],
        execution_mode="real",
    )
    conv_ok = next(c for c in checks_ok if c.name == "plugin_code_convention")
    assert conv_ok.passed is True


# ---------------------------------------------------------------------------
# 全工种资产命名契约：美术 SVG / 文案 JSON / 程序模块 / 音频 WAV 同一张表强对齐
# ---------------------------------------------------------------------------


def test_asset_naming_contract_table_is_aligned_for_art_copy_system_and_audio(
    tmp_path: Path,
) -> None:
    """[命名契约][TWK-05] 所有工种共享同一张命名表，且提示词逐工种都携带该表。"""
    import json
    from types import SimpleNamespace

    from app.models.l2 import AudioAssetContractItem
    from app.services.l3_engine import L3Engine

    sandbox = tmp_path / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": "1.0",
        "assets": {
            "bg_night_sea": {
                "asset_id": "bg_night_sea",
                "path": "assets/svg/mod/base/bg.svg",
                "kind": "svg",
                "label": "夜海背景",
            },
            "sfx_hit": {
                "asset_id": "sfx_hit",
                "path": "assets/audio/mod/old/a01-sfx_hit.wav",
                "kind": "wav",
                "label": "命中",
            },
        },
    }
    (sandbox / "asset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    art_spec = SimpleNamespace(
        task_id="t_art", discipline="art", title="美术",
        asset_ids=["ui_shop_panel", "ui_coin_icon"],
        write_scopes=["assets/svg/mod/art_004.svg"],
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案",
        asset_ids=[], write_scopes=["assets/data/mod/copy.json"],
    )
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序",
        asset_ids=["ui_coin_icon"], write_scopes=["src/modules/mod/sys_001.js"],
    )
    audio_spec = SimpleNamespace(
        task_id="t_audio", discipline="audio", title="音频",
        asset_ids=["sfx_hit", "sfx_new"],
        write_scopes=[
            "assets/audio/new/a01-sfx_hit.wav",
            "assets/audio/new/a02-sfx_new.wav",
        ],
    )
    pkg = SimpleNamespace(
        audio_contract=[
            AudioAssetContractItem(asset_id="sfx_hit", label="命中"),
            AudioAssetContractItem(asset_id="sfx_new", label="新音效"),
        ],
        tasks=[art_spec, copy_spec, sys_spec, audio_spec],
        group_id="grp",
        is_pilot_slice=False,
        write_scopes=["assets/**", "src/**"],
    )
    engine = object.__new__(L3Engine)

    rows = engine._artifact_naming_contract(pkg, sandbox)
    by_id = {row["asset_id"]: row for row in rows}
    # 已登记资产沿用登记路径
    assert by_id["bg_night_sea"]["path"] == "assets/svg/mod/base/bg.svg"
    assert by_id["sfx_hit"]["path"] == "assets/audio/mod/old/a01-sfx_hit.wav"
    # 美术：多个 asset_ids 共享同一规范 SVG 路径
    assert by_id["ui_shop_panel"]["path"] == "assets/svg/mod/art_004.svg"
    assert by_id["ui_coin_icon"]["path"] == "assets/svg/mod/art_004.svg"
    # 文案：规范 JSON 路径登记为 narrative 资产
    copy_id = engine._narrative_asset_id(copy_spec)
    assert by_id[copy_id]["kind"] == "narrative"
    assert by_id[copy_id]["path"] == "assets/data/mod/copy.json"
    # 程序模块与新增音频
    assert by_id["module:t_sys"]["path"] == "src/modules/mod/sys_001.js"
    assert by_id["sfx_new"]["path"] == "assets/audio/new/a02-sfx_new.wav"

    for discipline in ("system", "art", "narrative", "audio"):
        prompt = engine._format_artifact_naming_contract_prompt(
            pkg, sandbox, discipline=discipline
        )
        assert "项目资产命名契约" in prompt
        assert "ui_shop_panel | svg | assets/svg/mod/art_004.svg" in prompt
        assert f"{copy_id} | narrative | assets/data/mod/copy.json" in prompt
        assert "module:t_sys | module | src/modules/mod/sys_001.js" in prompt
        assert "强制规则" in prompt and "不得改名" in prompt


def test_asset_naming_contract_mechanical_gate_blocks_svg_and_copy_drift(
    tmp_path: Path,
) -> None:
    """[命名契约] 未登记 SVG 或文案写错规范路径，机械门必须拦截。"""
    import json
    from types import SimpleNamespace

    from app.services.l3_engine import L3Engine

    sandbox = tmp_path / "sandbox"
    art_rel = "assets/svg/mod/art_004.svg"
    copy_rel = "assets/data/mod/copy.json"
    copy_id = "copy_t_copy"
    (sandbox / art_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / art_rel).write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>',
        encoding="utf-8",
    )
    (sandbox / copy_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / copy_rel).write_text(json.dumps({"title": "灯塔守夜人"}), encoding="utf-8")
    manifest = {
        "version": "1.0",
        "assets": {
            "ui_shop_panel": {"asset_id": "ui_shop_panel", "path": art_rel, "kind": "svg", "label": "商店面板"},
            "ui_coin_icon": {"asset_id": "ui_coin_icon", "path": art_rel, "kind": "svg", "label": "金币"},
            copy_id: {"asset_id": copy_id, "path": copy_rel, "kind": "narrative", "label": "文案"},
        },
    }
    manifest_path = sandbox / "asset_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    art_spec = SimpleNamespace(
        task_id="t_art", discipline="art", title="美术",
        asset_ids=["ui_shop_panel", "ui_coin_icon"], write_scopes=[art_rel],
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案",
        asset_ids=[], write_scopes=[copy_rel],
    )
    pkg = SimpleNamespace(
        write_scopes=["assets/**"], tasks=[art_spec, copy_spec], audio_contract=[]
    )
    engine = object.__new__(L3Engine)

    def naming_check(changed: list[str]):
        checks = engine._run_mechanical_checks(
            sandbox_dir=sandbox,
            changed_files=changed,
            pkg=pkg,
            platform_paths=["asset_manifest.json"],
            execution_mode="real",
        )
        return next(c for c in checks if c.name == "asset_naming_contract")

    ok = naming_check([art_rel, copy_rel, "asset_manifest.json"])
    assert ok.passed is True, ok.detail

    # 美术改名/另起别名：未登记 SVG 被拦截
    rogue_svg = "assets/svg/mod/renamed_coin.svg"
    (sandbox / rogue_svg).write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><circle cx="5" cy="5" r="4"/></svg>',
        encoding="utf-8",
    )
    drift_svg = naming_check([rogue_svg])
    assert drift_svg.passed is False
    assert rogue_svg in drift_svg.detail and "未在 asset_manifest.json 登记" in drift_svg.detail

    # 文案登记路径与规范路径不一致被拦截
    drifted = json.loads(json.dumps(manifest))
    drifted["assets"][copy_id]["path"] = "assets/data/mod/other_copy.json"
    manifest_path.write_text(json.dumps(drifted, ensure_ascii=False), encoding="utf-8")
    drift_copy = naming_check([copy_rel, "asset_manifest.json"])
    assert drift_copy.passed is False
    assert "copy_t_copy" in drift_copy.detail and "与规范路径" in drift_copy.detail


@pytest.mark.asyncio
async def test_real_art_and_narrative_writers_follow_canonical_naming_and_register(
    tmp_path: Path,
) -> None:
    """[命名契约][TWK-05] 真实模式下美术/文案按规范路径落盘并登记到 manifest。"""
    import json
    from types import SimpleNamespace

    from app.models.l3 import TaskExecutionRecord
    from app.services.l3_engine import (
        GeneratedNarrativeContent,
        GeneratedNarrativeOutput,
        GeneratedSvgOutput,
        L3Engine,
    )

    class _LLM:
        def __init__(self, payload: Any) -> None:
            self.payload = payload
            self.calls: list[dict[str, Any]] = []

        async def invoke_structured(self, slot: str, **kwargs: Any) -> Any:
            self.calls.append({"slot": slot, **kwargs})
            return (self.payload, SimpleNamespace(model_id="m1", family="fam-x"))

    engine = object.__new__(L3Engine)
    engine.projects = SimpleNamespace(clear_model_failure_attention=lambda *a, **k: None)
    engine.event_bus = SimpleNamespace(emit_event=lambda **k: None)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    (sandbox / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
    art_rel = "assets/svg/mod/art_004.svg"
    copy_rel = "assets/data/mod/copy.json"
    art_spec = SimpleNamespace(
        task_id="t_art", discipline="art", title="美术", requirement_summary="画商店",
        asset_ids=["ui_shop_panel", "ui_coin_icon"], write_scopes=[art_rel],
        acceptance_clauses=[], asset_ids_note=None,
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案", requirement_summary="写文案",
        asset_ids=[], write_scopes=[copy_rel], acceptance_clauses=[],
    )
    pkg = SimpleNamespace(
        tasks=[art_spec, copy_spec], audio_contract=[], group_id="grp_feature",
        title="切片", hard_constraints_summary="", adjacent_interfaces=[],
        acceptance_clauses=[], is_pilot_slice=False, write_scopes=["assets/**"],
    )
    engine.llm_client = _LLM(
        GeneratedSvgOutput(
            asset_id="ui_shop_panel", file_path=art_rel,
            svg_markup='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>',
            label="商店面板",
        )
    )
    await engine._produce_task_real(
        project_id="pid", engine_id="html5_web", sandbox_dir=sandbox, pkg=pkg,
        spec=art_spec, rec=TaskExecutionRecord(task_id="t_art", group_id="grp_feature", discipline="art", title="美术"),
        project_name="星核巡航者", idea_text="灯塔", attempt_feedback="", prior_contents={}, is_rework=False,
    )
    prompt = engine.llm_client.calls[0]["user_prompt"]
    assert "项目资产命名契约" in prompt
    assert "ui_coin_icon | svg | assets/svg/mod/art_004.svg" in prompt
    manifest = json.loads((sandbox / "asset_manifest.json").read_text(encoding="utf-8"))
    # 一个 SVG 承载多个资产时全部登记为同一规范路径
    assert manifest["assets"]["ui_shop_panel"]["path"] == art_rel
    assert manifest["assets"]["ui_coin_icon"]["path"] == art_rel
    assert (sandbox / art_rel).is_file()

    engine.llm_client = _LLM(
        GeneratedNarrativeOutput(file_path=copy_rel, title="灯塔守夜人", hud_hints={"score": "得分"})
    )
    await engine._produce_task_real(
        project_id="pid", engine_id="html5_web", sandbox_dir=sandbox, pkg=pkg,
        spec=copy_spec, rec=TaskExecutionRecord(task_id="t_copy", group_id="grp_feature", discipline="narrative", title="文案"),
        project_name="星核巡航者", idea_text="灯塔", attempt_feedback="", prior_contents={}, is_rework=False,
    )
    prompt = engine.llm_client.calls[0]["user_prompt"]
    assert "项目资产命名契约" in prompt
    assert "copy_t_copy | narrative | assets/data/mod/copy.json" in prompt
    manifest = json.loads((sandbox / "asset_manifest.json").read_text(encoding="utf-8"))
    assert manifest["assets"]["copy_t_copy"]["kind"] == "narrative"
    assert manifest["assets"]["copy_t_copy"]["path"] == copy_rel
    assert (sandbox / copy_rel).is_file()

    pkg.spec_version = "v1.0.0"
    pkg.source_revision_id = ""
    pkg.slice_contract = _make_frozen_slice_contract(
        group_id=pkg.group_id,
        copy_keys=[{"key": "resume_hint", "text": " 继续游戏 ", "referenced_by": copy_spec.task_id}],
    )
    engine.llm_client = _LLM(
        GeneratedNarrativeContent(file_path=copy_rel, title="新标题", hud_hints={"score": "得分"})
    )
    await engine._produce_task_real(
        project_id="pid", engine_id="html5_web", sandbox_dir=sandbox, pkg=pkg,
        spec=copy_spec, rec=TaskExecutionRecord(task_id="t_copy", group_id=pkg.group_id, discipline="narrative", title="文案"),
        project_name="通用测试", idea_text="回合制谜题", attempt_feedback="", prior_contents={}, is_rework=False,
    )
    assert "interaction_copy" not in engine.llm_client.calls[0]["schema"].model_fields
    narrative = json.loads((sandbox / copy_rel).read_text(encoding="utf-8"))
    assert narrative["title"] == "新标题" and narrative["hud_hints"] == {"score": "得分"}
    assert narrative["interaction_copy"] == {"resume_hint": " 继续游戏 "}


def test_manifest_allows_only_planned_svg_path_sharing() -> None:
    from app.services.l3_engine import merge_asset_manifest_data

    path = "assets/svg/status.svg"
    panels = {
        "regular_panel": {"path": path, "kind": "svg"},
        "warning_panel": {"path": path, "kind": "svg"},
    }
    incoming = {"assets": panels}
    with pytest.raises(ValueError, match="资产路径冲突"):
        merge_asset_manifest_data({}, incoming, reject_conflicts=True)

    merged = merge_asset_manifest_data(
        {}, incoming, reject_conflicts=True, shared_svg_assets={path: set(panels)}
    )
    assert merged["assets"] == panels
    # Re-ingesting prior manifest entries cannot require the prior task's plan.
    assert merge_asset_manifest_data(merged, incoming, reject_conflicts=True) == merged

    with pytest.raises(ValueError, match="资产路径冲突"):
        merge_asset_manifest_data(
            merged,
            {"assets": {"foreign_panel": {"path": path, "kind": "svg"}}},
            reject_conflicts=True,
        )


def test_interaction_copy_key_contract_prompt_publishes_system_keys_and_naming_rules(
    tmp_path: Path,
) -> None:
    """[命名契约] 文案键命名规则与系统模块实际引用键对 narrative/system 双向公开。"""
    import json
    from types import SimpleNamespace

    from app.services.l3_engine import L3Engine

    sandbox = tmp_path / "sandbox"
    sys_rel = "src/modules/mod_night_log/sys_req_001.js"
    copy_rel = "assets/data/mod_night_log/grp_feature_slice_1_narrative.json"
    (sandbox / sys_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / sys_rel).write_text(
        'readInteractionCopy("shop_buy_firerate"); readInteractionCopy("buy_damage");\n'
        'readInteractionCopy("buy_core_repair"); readInteractionCopy("shop_buy_firerate_insufficient");\n'
        'emit("internal_action");\n',
        encoding="utf-8",
    )
    (sandbox / copy_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / copy_rel).write_text(
        json.dumps({"interaction_copy": {"buy_damage": "升级伤害"}, "title": "夜班"}, ensure_ascii=False),
        encoding="utf-8",
    )
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序", asset_ids=[],
        write_scopes=[sys_rel],
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案", asset_ids=[],
        write_scopes=[copy_rel],
    )
    pkg = SimpleNamespace(
        tasks=[sys_spec, copy_spec], audio_contract=[],
        group_id="grp_feature_slice_1", write_scopes=["src/**", "assets/**"],
        is_pilot_slice=False,
    )
    engine = object.__new__(L3Engine)

    narrative_prompt = engine._format_artifact_naming_contract_prompt(
        pkg, sandbox, discipline="narrative"
    )
    assert "小写 snake_case" in narrative_prompt
    assert "readInteractionCopy" in narrative_prompt
    assert "internal_action" not in narrative_prompt
    assert "系统模块实际引用的交互文案键" in narrative_prompt
    for key in ("shop_buy_firerate", "buy_damage", "buy_core_repair", "shop_buy_firerate_insufficient"):
        assert key in narrative_prompt

    system_prompt = engine._format_artifact_naming_contract_prompt(
        pkg, sandbox, discipline="system"
    )
    assert "narrative 现有 interaction_copy 键" in system_prompt
    assert "buy_damage" in system_prompt
    assert "小写 snake_case" in system_prompt

    qa_prompt = engine._format_artifact_naming_contract_prompt(
        pkg, sandbox, discipline="independent_qa"
    )
    assert "系统模块实际引用的交互文案键" in qa_prompt
    assert "shop_buy_firerate" in qa_prompt


def test_interaction_copy_key_closure_gate_blocks_prefix_drift_and_missing_keys(
    tmp_path: Path,
) -> None:
    """[命名契约] 系统模块引用 narrative 未定义键或非 snake_case 键名，机械门直接拦截。"""
    import json
    from types import SimpleNamespace

    from app.services.l3_engine import L3Engine

    sandbox = tmp_path / "sandbox"
    sys_rel = "src/modules/mod_night_log/sys_req_001.js"
    copy_rel = "assets/data/mod_night_log/grp_feature_slice_1_narrative.json"
    (sandbox / sys_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / copy_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / "asset_manifest.json").write_text(
        json.dumps({
            "version": "1.0",
            "assets": {
                "copy_t_copy": {
                    "asset_id": "copy_t_copy", "path": copy_rel,
                    "kind": "narrative", "label": "文案",
                }
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序", asset_ids=[],
        write_scopes=[sys_rel],
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案", asset_ids=[],
        write_scopes=[copy_rel],
    )
    pkg = SimpleNamespace(
        write_scopes=["src/**", "assets/**"], tasks=[sys_spec, copy_spec], audio_contract=[]
    )
    engine = object.__new__(L3Engine)

    def copy_check():
        checks = engine._run_mechanical_checks(
            sandbox_dir=sandbox,
            changed_files=[sys_rel, copy_rel, "asset_manifest.json"],
            pkg=pkg,
            platform_paths=["asset_manifest.json"],
            execution_mode="real",
        )
        return next(c for c in checks if c.name == "slice_contract_copy_keys")

    # 复现真实故障：系统用 shop_buy_firerate（shop_ 前缀 + firerate 连写），narrative 用 shop_buy_fire_rate
    (sandbox / sys_rel).write_text(
        'readInteractionCopy("shop_buy_firerate"); readInteractionCopy("shop_buy_firerate_insufficient");\n',
        encoding="utf-8",
    )
    (sandbox / copy_rel).write_text(
        json.dumps({"interaction_copy": {
            "shop_buy_fire_rate": "升级射速",
            "shop_buy_fire_rate_insufficient": "金币不足",
        }}, ensure_ascii=False),
        encoding="utf-8",
    )
    failed = copy_check()
    assert failed.passed is False
    assert "shop_buy_firerate" in failed.detail
    assert "未定义的文案键" in failed.detail

    # 非 snake_case 键名（大小写混写）直接判命名违规
    (sandbox / sys_rel).write_text(
        'readInteractionCopy("buy_FireRate");\n',
        encoding="utf-8",
    )
    (sandbox / copy_rel).write_text(
        json.dumps({"interaction_copy": {"buy_FireRate": "升级射速"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    camel = copy_check()
    assert camel.passed is False
    assert "必须为小写 snake_case" in camel.detail

    # 合理的 shop_ 标签键（如 shop_panel_title）不得被误杀
    (sandbox / sys_rel).write_text(
        'readInteractionCopy("shop_panel_title"); readInteractionCopy("shop_coin_label");\n',
        encoding="utf-8",
    )
    (sandbox / copy_rel).write_text(
        json.dumps({"interaction_copy": {
            "shop_panel_title": "灯塔商店",
            "shop_coin_label": "金币",
        }}, ensure_ascii=False),
        encoding="utf-8",
    )
    shop_labels_ok = copy_check()
    assert shop_labels_ok.passed is True, shop_labels_ok.detail

    # 按命名契约修正：snake_case、无 shop_ 前缀、narrative 逐字提供系统引用的键
    (sandbox / sys_rel).write_text(
        'readInteractionCopy("buy_fire_rate"); readInteractionCopy("buy_fire_rate_insufficient"); readInteractionCopy("buy_damage");\n',
        encoding="utf-8",
    )
    (sandbox / copy_rel).write_text(
        json.dumps({"interaction_copy": {
            "buy_fire_rate": "升级射速",
            "buy_fire_rate_insufficient": "金币不足",
        }}, ensure_ascii=False),
        encoding="utf-8",
    )
    missing = copy_check()
    assert missing.passed is False
    assert "未定义的文案键 'buy_damage'" in missing.detail

    (sandbox / copy_rel).write_text(
        json.dumps({"interaction_copy": {
            "buy_fire_rate": "升级射速",
            "buy_fire_rate_insufficient": "金币不足",
            "buy_damage": "升级伤害",
        }}, ensure_ascii=False),
        encoding="utf-8",
    )
    ok = copy_check()
    assert ok.passed is True, ok.detail


def test_numeric_contract_prompt_publishes_system_constants_to_art_and_narrative(
    tmp_path: Path,
) -> None:
    """[数值契约] 系统模块落盘后的数值常量注入美术/文案/QA 提示，避免跨工种敌人数与价格漂移。"""
    from types import SimpleNamespace

    from app.services.l3_engine import L3Engine

    sandbox = tmp_path / "sandbox"
    sys_rel = "src/modules/mod_night_log/sys_req_001.js"
    copy_rel = "assets/data/mod_night_log/grp_feature_slice_1_narrative.json"
    art_rel = "assets/svg/mod_night_log/art_004.svg"
    (sandbox / sys_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / sys_rel).write_text(
        "var WAVE_ENEMY_TABLE = [8, 10, 12, 14, 6];\n"
        "var ELITE_WAVE_INDEX = 4;\n"
        "var ELITE_COUNT = 6;\n"
        "var CORE_MAX_HP = 100;\n"
        "var UPGRADE_DEFS = {\n"
        "  fire_rate: { price: 5, growth: 2 },\n"
        "  damage: { price: 6, growth: 2 },\n"
        "};\n",
        encoding="utf-8",
    )
    (sandbox / art_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / art_rel).write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序", asset_ids=[],
        write_scopes=[sys_rel],
    )
    art_spec = SimpleNamespace(
        task_id="t_art", discipline="art", title="美术", asset_ids=["ui_night_log_card"],
        write_scopes=[art_rel],
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案", asset_ids=[],
        write_scopes=[copy_rel],
    )
    pkg = SimpleNamespace(
        tasks=[sys_spec, art_spec, copy_spec], audio_contract=[],
        group_id="grp_feature_slice_1", write_scopes=["src/**", "assets/**"],
        is_pilot_slice=False,
    )
    engine = object.__new__(L3Engine)

    for discipline in ("art", "narrative", "independent_qa"):
        prompt = engine._format_artifact_naming_contract_prompt(
            pkg, sandbox, discipline=discipline
        )
        assert "系统模块数值契约" in prompt
        assert "WAVE_ENEMY_TABLE = [8, 10, 12, 14, 6]" in prompt
        assert "ELITE_COUNT = 6" in prompt
        assert "ELITE_WAVE_INDEX = 4" in prompt
        assert "CORE_MAX_HP = 100" in prompt
        assert "UPGRADE_DEFS = { fire_rate: { price: 5, growth: 2 }, damage: { price: 6, growth: 2 }, }" in prompt
        assert "WAVE_ENEMY_TABLE 的第 N 项是第 N 波敌人总数（含精英）" in prompt
        assert "禁止自行编造、换算或叠加" in prompt

    # 系统模块尚未落盘（全新切片第一次生产）时优雅降级，不出现空数值契约段
    sys_file = sandbox / sys_rel
    sys_file.unlink()
    fresh_prompt = engine._format_artifact_naming_contract_prompt(
        pkg, sandbox, discipline="narrative"
    )
    assert "系统模块数值契约" not in fresh_prompt


def test_js_syntax_failure_detail_carries_actionable_parser_message(tmp_path: Path) -> None:
    """[命名契约/返工闭环] JS 语法错误必须带解析器定位信息，返工反馈不能只有空泛的校验失败。"""
    import shutil

    from app.services.l3_engine import _check_js_syntax

    if not shutil.which("node"):
        import pytest
        pytest.skip("node 不可用")
    bad = tmp_path / "sys_req_001.js"
    bad.write_text("function broken( {\n  return 1;\n}\n", encoding="utf-8")
    passed, detail = _check_js_syntax(bad)
    assert passed is False
    assert "sys_req_001.js" in detail
    assert "SyntaxError" in detail
    assert len(detail) > len("JS 语法错误 (sys_req_001.js): ")


def test_art_display_state_prompt_injects_wave_and_shop_tables(tmp_path: Path) -> None:
    """[HUM-02][TWK-06][数值契约/显示状态] 美术提示注入确定性波次表与商店状态表，禁止跨波混搭与孤立数字。"""
    import json
    from types import SimpleNamespace

    sandbox = tmp_path / "sandbox"
    sys_rel = "src/modules/mod_night_log/sys_req_001.js"
    copy_rel = "assets/data/mod_night_log/grp_feature_slice_1_narrative.json"
    art_rel = "assets/svg/mod_night_log/art_004.svg"
    (sandbox / sys_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / copy_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / sys_rel).write_text(
        "var WAVE_ENEMY_TABLE = [6, 8, 10, 12, 14];\n"
        "var ELITE_WAVE_INDEX = 5;\n"
        "var ELITE_COUNT = 6;\n"
        "var CORE_MAX_HP = 100;\n"
        "var KILL_COIN_TABLE = [2, 2, 3, 3, 4];\n"
        "var UPGRADE_ORDER = ['core_repair', 'fire_rate', 'damage'];\n"
        "var UPGRADE_DEFS = {\n"
        "  core_repair: { name: '核心修复', price: 5, growth: 2 },\n"
        "  fire_rate: { name: '射速', price: 6, growth: 2 },\n"
        "  damage: { name: '伤害', price: 8, growth: 2 },\n"
        "};\n"
        "var INTERACTION_COPY_KEYS = ['buy_core_repair', 'buy_fire_rate', 'buy_damage'];\n"
        "function pickRecommendedKey(coins, levels) {\n"
        "  var order = ['core_repair', 'fire_rate', 'damage'];\n"
        "  for (var i = 0; i < order.length; i++) {\n"
        "    var id = order[i];\n"
        "    if (coins >= UPGRADE_DEFS[id].price) return id;\n"
        "  }\n"
        "  return null;\n"
        "}\n",
        encoding="utf-8",
    )
    (sandbox / copy_rel).write_text(
        json.dumps({
            "briefings": [
                "第一波短句", "第二波短句", "第三波短句", "第四波短句", "第五波短句",
            ],
            "interaction_copy": {
                "buy_core_repair": "升级核心修复",
                "buy_fire_rate": "升级射速",
                "buy_damage": "升级伤害",
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (sandbox / art_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / art_rel).write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序", asset_ids=[],
        write_scopes=[sys_rel],
    )
    art_spec = SimpleNamespace(
        task_id="t_art", discipline="art", title="美术", asset_ids=["ui_night_log_card"],
        write_scopes=[art_rel],
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案", asset_ids=[],
        write_scopes=[copy_rel],
    )
    pkg = SimpleNamespace(
        tasks=[sys_spec, art_spec, copy_spec], audio_contract=[],
        group_id="grp_feature_slice_1", write_scopes=["src/**", "assets/**"],
        is_pilot_slice=False,
    )
    engine = object.__new__(L3Engine)

    art_prompt = engine._format_artifact_naming_contract_prompt(pkg, sandbox, discipline="art")
    assert "夜班日志卡显示状态表" in art_prompt
    assert "第 3 波 | 敌人数 10 | 否 | 第三波短句" in art_prompt
    assert "第 5 波 | 敌人数 14 | 是（精英 6 只，已含在敌人数内） | 第五波短句" in art_prompt
    assert "核心血量上限为 CORE_MAX_HP = 100，当前血量由运行时传入" in art_prompt
    assert "禁止跨波混搭" in art_prompt
    assert "ui_highlight_number" in art_prompt and "禁止出现没有波次标签的孤立" in art_prompt

    # 金币=6 时 core_repair(5)/fire_rate(6) 可负担、damage(8) 不可负担，推荐由 pickRecommendedKey 算出。
    assert "金币=6（示例：既有可负担又有不可负担项），pickRecommendedKey 推荐 = core_repair" in art_prompt
    assert "core_repair | 核心修复 | 5 | 可购买 | 是（推荐）" in art_prompt
    assert "damage | 伤害 | 8 | 金币不足（不可购买，禁用样式） | 否" in art_prompt
    # 金币=19 时三项全可负担，推荐仍必须是 core_repair。
    assert "金币=19（示例：三项全部可负担），pickRecommendedKey 推荐 = core_repair" in art_prompt
    assert "function pickRecommendedKey" in art_prompt
    assert "禁止把示例金币、可购买性或推荐项写入正式界面" in art_prompt
    assert "推荐项必须在可负担集合内" in art_prompt

    narrative_prompt = engine._format_artifact_naming_contract_prompt(
        pkg, sandbox, discipline="narrative"
    )
    assert "夜班日志卡显示状态表" in narrative_prompt
    assert "第 1 波 | 敌人数 6 | 否 | 第一波短句" in narrative_prompt

    system_prompt = engine._format_artifact_naming_contract_prompt(
        pkg, sandbox, discipline="system"
    )
    assert "到第 5 波前累计可得击杀金币 = 94" in system_prompt
    assert "core_repair 价格 = 5；到第 5 波前累计可得击杀金币 = 94" in system_prompt
    assert "当前满足" in system_prompt
    assert "禁止 coin_subsidy" in system_prompt
    assert "readInteractionCopy" in system_prompt


def test_interaction_copy_reads_in_js_and_gdscript() -> None:
    from app.services.interaction_copy import CopyRead, find_copy_reads

    js = """// readInteractionCopy("in_comment");
const INTERACTION_COPY_KEYS = ["in_declaration"];
function readInteractionCopy(key) { return narrative.interaction_copy[key]; }
const event = { id: "action_started", hint: "readInteractionCopy('in_string')" };
emit("action_started");
render(readInteractionCopy("action_started"));
render(narrative.interaction_copy?.["tutorial"]);
render(narrative["interaction_copy"].panel_title);
narrative.interaction_copy["write_only"] = "";
render(narrative.interaction_copy[keyFromEvent]);
render(`<p>${readInteractionCopy("in_template")}</p>`);
const pattern = /readInteractionCopy("in_regex")/;
const copyText = key => narrative.interaction_copy[key];
render(copyText("arrow_reader"));
"""
    assert find_copy_reads(js) == [
        CopyRead(6, "action_started"), CopyRead(7, "tutorial"), CopyRead(8, "panel_title"),
        CopyRead(10, None), CopyRead(11, "in_template"), CopyRead(14, "arrow_reader"),
    ]

    gd = """# read_interaction_copy("in_comment")
func read_interaction_copy(key: String) -> String:
    return narrative.interaction_copy.get(key, "")
func interact():
    emit_signal("action_started")
    label.text = read_interaction_copy("panel_title")
    hint.text = narrative.interaction_copy.get("tutorial", "")
"""
    assert find_copy_reads(gd, gdscript=True) == [CopyRead(6, "panel_title"), CopyRead(7, "tutorial")]


def test_interaction_copy_traces_wrappers_to_constants_and_reports_the_breakpoint() -> None:
    from app.services.interaction_copy import find_copy_reads, frozen_replacement_hint

    js = """(function () {
  const LABELS = Object.freeze({ open: "open_panel", close: "closePanel" });
  function fetchLabel(game, key) {
    const table = game.narrative.interaction_copy;
    return game.readInteractionCopy(key) || table[key];
  }
  function show(game, id) { return fetchLabel(game, id); }
  const present = show;
  emit("unregistered_event");
  render(present(game, expanded ? LABELS.open : LABELS["close"]));
  render(show(game, LABELS.missing));
  render(show(game, externalKey));
})();
"""
    reads = find_copy_reads(js)
    assert [(r.line, r.key) for r in reads] == [
        (10, "open_panel"), (10, "closePanel"), (11, None), (12, None),
    ]
    assert "第 5 行读取 readInteractionCopy" in reads[1].trace
    assert any("第 10 行调用 present" in step for step in reads[1].trace)
    assert any("LABELS.close" in step for step in reads[1].trace)
    assert "字段 'missing'" in reads[2].reason
    assert "externalKey" in reads[3].reason
    assert "'close_panel'" in frozen_replacement_hint("closePanel", {"close_panel": "关闭面板"})
    assert "唯一同词候选" in frozen_replacement_hint("panel_close", {"close_panel": "关闭面板"})
    assert "找不到可确认" in frozen_replacement_hint("other", {"close_panel": "关闭面板"})

    gd = """const LABELS := {"open": "open_panel", "close": "close_panel"}
func lookup(game, key: String):
    return game.narrative.interaction_copy.get(key, "")
func present(game, expanded: bool):
    return lookup(game, LABELS.open if expanded else LABELS["close"])
"""
    assert [(r.line, r.key) for r in find_copy_reads(gd, gdscript=True)] == [
        (5, "open_panel"), (5, "close_panel"),
    ]

    methods = """const ui = { caption(key = "menu_open") { return game.readInteractionCopy(key); } };
const labels = { close: "menu_close" }, index = "close";
const prefix = "menu";
render(ui.caption());
render(ui.caption(labels[index]));
render(ui.caption(`${prefix}_ready`));
"""
    assert [(r.line, r.key) for r in find_copy_reads(methods)] == [
        (4, "menu_open"), (5, "menu_close"), (6, "menu_ready"),
    ]


def test_interaction_copy_traces_reaching_values_through_returns_and_assignments() -> None:
    from app.services.interaction_copy import find_copy_reads

    source = """function label(value) {
  if (value) return 'label_high';
  return 'label_low';
}
function panel(state, ready, count) {
  if (ready) state.key = label(count);
  else state['key'] = 'label_waiting';
  state.unrelated = 'internal_value';
  copyText(state.key);
  const data = { key: 'superseded_value' };
  if (ready) { data.key = 'title_ready'; } else { data.key = 'title_waiting'; }
  copyText(data.key);
  let local;
  if (ready) local = 'note_ready';
  else if (count) local = 'note_partial';
  else local = 'note_waiting';
  copyText(local);
  local = 'later_write';
  let maybe;
  if (ready) maybe = 'known_key';
  copyText(maybe);
}
const identity = (key) => key;
copyText(identity('argument_key'));
identity('unrelated_call');
function sometimes() { if (ready) return 'valid_key'; }
copyText(sometimes());
"""
    reads = find_copy_reads(source)
    assert [(read.line, read.key) for read in reads] == [
        (9, "label_high"), (9, "label_low"), (9, "label_waiting"),
        (12, "title_ready"), (12, "title_waiting"),
        (17, "note_ready"), (17, "note_partial"), (17, "note_waiting"),
        (21, "known_key"), (21, None), (24, "argument_key"), (27, "valid_key"), (27, None),
    ]
    assert any("返回值" in step for step in reads[0].trace)
    assert "所有赋值路径" in reads[9].reason
    assert "没有可确认的返回值" in reads[-1].reason


def test_interaction_copy_gdscript_tracks_branch_returns_but_preserves_unknown_loop_paths() -> None:
    from app.services.interaction_copy import find_copy_reads

    source = """func choose(ready, count):
    var key: String
    if ready:
        key = "ready"
    elif count:
        key = "partial"
    else:
        key = "waiting"
    return key
func draw(ready, count):
    read_interaction_copy(choose(ready, count))
    var key: String
    while ready:
        key = "from_loop"
    read_interaction_copy(key)
"""
    assert [(read.line, read.key) for read in find_copy_reads(source, gdscript=True)] == [
        (11, "ready"), (11, "partial"), (11, "waiting"), (15, "from_loop"), (15, None),
    ]


def test_interaction_copy_excludes_exit_paths_and_keeps_aliased_mutation_unknown() -> None:
    from app.services.interaction_copy import find_copy_reads

    source = """function panel(ready) {
  let key;
  if (!ready) { return; }
  else { key = 'ready'; }
  copyText(key);
  const model = { key: 'old_key' };
  const alias = model;
  alias.key = externalValue;
  copyText(model.key);
}
"""
    assert [(read.line, read.key) for read in find_copy_reads(source)] == [
        (5, "ready"), (9, "old_key"), (9, None),
    ]


def test_mechanical_gate_svg_wave_enemy_numbers_match_system_table(tmp_path: Path) -> None:
    """[数值契约/显示状态] SVG 文本中明确的“第N波 + 敌人数M”必须与 WAVE_ENEMY_TABLE 一致，不误报无标签数字。"""
    from types import SimpleNamespace

    sandbox = tmp_path / "sandbox"
    sys_rel = "src/modules/mod_night_log/sys_req_001.js"
    svg_rel = "assets/svg/mod_night_log/art_004.svg"
    (sandbox / sys_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / svg_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / sys_rel).write_text(
        "var WAVE_ENEMY_TABLE = [6, 8, 10, 12, 14];\n", encoding="utf-8"
    )
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序", asset_ids=[],
        write_scopes=[sys_rel],
    )
    art_spec = SimpleNamespace(
        task_id="t_art", discipline="art", title="美术", asset_ids=["ui_night_log_card"],
        write_scopes=[svg_rel],
    )
    pkg = SimpleNamespace(
        write_scopes=["src/**", "assets/**"], tasks=[sys_spec, art_spec],
        audio_contract=[], group_id="grp_feature_slice_1", is_pilot_slice=False,
    )
    engine = object.__new__(L3Engine)
    svg_path = sandbox / svg_rel

    def svg_check():
        checks = engine._run_mechanical_checks(
            sandbox_dir=sandbox,
            changed_files=[svg_rel],
            pkg=pkg,
            platform_paths=[],
            execution_mode="real",
        )
        return next(c for c in checks if c.name == "svg_wave_numeric_consistency")

    svg_path.write_text(
        "<svg xmlns='http://www.w3.org/2000/svg'>"
        "<text>第 3 波 敌人数 12</text>"
        "<text>第 2 波 · 敌人数 8</text>"
        "<text>敌人数 7 第 1 波</text>"
        "<text>ui_highlight_number 10</text>"
        "<text>ui_highlight_number 12</text>"
        "</svg>",
        encoding="utf-8",
    )
    failed = svg_check()
    assert failed.passed is False
    assert "第 3 波敌人数 12" in failed.detail and "WAVE_ENEMY_TABLE[2] = 10" in failed.detail
    assert "敌人数 7 / 第 1 波" in failed.detail and "WAVE_ENEMY_TABLE[0] = 6" in failed.detail
    assert "10" in failed.detail and "ui_highlight_number 10" not in failed.detail
    assert failed.detail.count("ui_highlight_number") == 0

    svg_path.write_text(
        "<svg xmlns='http://www.w3.org/2000/svg'>"
        "<text>第 3 波 · 敌人数 10</text>"
        "<text>第 2 波 · 敌人数 8</text>"
        "<text>敌人数 6 第 1 波</text>"
        "<text>第1波敌人数6 / 第5波敌人数14含精英2</text>"
        "<text>ui_highlight_number 10</text>"
        "</svg>",
        encoding="utf-8",
    )
    ok = svg_check()
    assert ok.passed is True, ok.detail


def test_mechanical_gate_coin_source_integrity_rejects_runtime_subsidy(tmp_path: Path) -> None:
    """[货币来源] 系统模块禁止 coin_subsidy 或在可负担性函数中直接补贴 coins 余额。"""
    from types import SimpleNamespace

    sandbox = tmp_path / "sandbox"
    sys_rel = "src/modules/mod_night_log/sys_req_001.js"
    (sandbox / sys_rel).parent.mkdir(parents=True, exist_ok=True)
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序", asset_ids=[],
        write_scopes=[sys_rel],
    )
    pkg = SimpleNamespace(
        write_scopes=["src/**", "assets/**"], tasks=[sys_spec], audio_contract=[]
    )
    engine = object.__new__(L3Engine)
    sys_path = sandbox / sys_rel

    def coin_check():
        checks = engine._run_mechanical_checks(
            sandbox_dir=sandbox,
            changed_files=[sys_rel],
            pkg=pkg,
            platform_paths=[],
            execution_mode="real",
        )
        return next(c for c in checks if c.name == "coin_source_integrity")

    sys_path.write_text(
        "function ensureEliteWaveRepairAffordable(state, price) {\n"
        "  if (state.coins < price) { state.coins += price - state.coins; }\n"
        "  return true;\n"
        "}\n",
        encoding="utf-8",
    )
    failed = coin_check()
    assert failed.passed is False
    assert "ensureEliteWaveRepairAffordable" in failed.detail
    assert "禁止" in failed.detail

    sys_path.write_text(
        "function ensureEliteWaveRepairAffordable(state, price) {\n"
        "  return state.coins >= price;\n"
        "}\n",
        encoding="utf-8",
    )
    ok = coin_check()
    assert ok.passed is True, ok.detail


# ---------------------------------------------------------------------------
# HUM-06 / ST-04 / CON-07: controlled legacy evidence-binding migration
# ---------------------------------------------------------------------------


def _strip_legacy_binding(state: Any, groups: set[str]) -> None:
    """Downgrade selected merged receipts + tasks to the legacy (unbound) shape."""
    for receipt in state.receipts:
        if receipt.group_id in groups and receipt.merged and receipt.receipt_kind == "merge":
            receipt.receipt_id = ""
            receipt.transaction_id = ""
            receipt.artifact_version = 0
            receipt.workspace_fingerprint = ""
            receipt.task_versions = {}
            receipt.evidence_binding = "native"
            receipt.backfilled_at = ""
            receipt.backfill_basis = ""
    for task in state.tasks.values():
        if task.group_id in groups:
            task.accepted_artifact_version = 0


def _raise_workspace_fingerprint(state: Any, workspace: Path) -> None:
    """Keep project-level fingerprint checks consistent after a test edits the workspace."""
    new_fp = compute_workspace_fingerprint(workspace)
    state.workspace_fingerprint = new_fp
    for receipt in state.receipts:
        if receipt.artifact_version == state.artifact_version and receipt.workspace_fingerprint:
            receipt.workspace_fingerprint = new_fp


@pytest.mark.asyncio
async def test_hum06_st04_con07_backfill_dry_run_apply_evidence_integrity_and_idempotent(
    tmp_path: Path,
) -> None:
    """[HUM-06][ST-04][CON-07] 旧回执受控迁移：dry-run 零改动，apply 补齐证据绑定并通过证据完整性检查，再次运行幂等。"""
    _settings, projects, _plugin, _llm, _l2_engine, l3, pid = _build_env(tmp_path)
    await l3.run_waves(pid, L3RunWaveRequest())
    _, _, _l2, state = projects.load_all(pid)
    artifact_version = state.artifact_version
    assert artifact_version > 0
    _strip_legacy_binding(state, {"grp_foundation", "grp_pilot"})
    projects.save_l3(pid, state)

    _, _, _l2, stripped = projects.load_all(pid)
    before_dump = stripped.model_dump(mode="json")
    legacy_groups = ("grp_foundation", "grp_pilot")
    old_receipts = {
        r.group_id: r.model_dump(mode="json")
        for r in stripped.receipts
        if r.group_id in legacy_groups and r.receipt_kind == "merge"
    }
    untouched_tasks = {
        tid: t.model_dump(mode="json")
        for tid, t in stripped.tasks.items()
        if t.group_id not in legacy_groups
    }
    final_before = stripped.final_report.model_dump(mode="json") if stripped.final_report else None
    task_versions_expected = {
        gid: {
            t.task_id: t.current_version
            for t in stripped.tasks.values()
            if t.group_id == gid
        }
        for gid in legacy_groups
    }

    # a-1) dry-run: reports what would be bound but writes nothing.
    dry = l3.backfill_legacy_evidence_binding(pid, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["applied"] is False
    dry_groups = {g["group_id"]: g for g in dry["groups"]}
    for gid in legacy_groups:
        assert dry_groups[gid]["status"] == "verified"
        assert dry_groups[gid]["legacy_receipt_indexes"]
        assert dry_groups[gid]["changes"]["receipts"]
        assert dry_groups[gid]["changes"]["verified_snapshot_files"]
    _, _, _l2, after_dry = projects.load_all(pid)
    assert after_dry.model_dump(mode="json") == before_dump

    # a-2) apply: bind legacy receipts/tasks without fabricating QA evidence.
    report = l3.backfill_legacy_evidence_binding(pid)
    assert report["applied"] is True
    applied_groups = {g["group_id"]: g for g in report["groups"]}
    for gid in legacy_groups:
        assert applied_groups[gid]["status"] == "applied"
        assert applied_groups[gid]["rejected"] is False
    _, _, _l2, after = projects.load_all(pid)
    for gid in legacy_groups:
        bound = [r for r in after.receipts if r.group_id == gid and r.receipt_kind == "merge"]
        assert len(bound) == 1
        receipt = bound[0]
        old = old_receipts[gid]
        assert receipt.receipt_id.startswith("rcpt_legacy_")
        assert receipt.transaction_id.startswith("legacy_tx_")
        assert receipt.artifact_version == artifact_version
        assert receipt.task_versions == task_versions_expected[gid]
        assert receipt.evidence_binding == "backfilled"
        assert receipt.backfilled_at
        assert "受控迁移" in receipt.backfill_basis
        assert "sha256" in receipt.backfill_basis
        assert gid in receipt.backfill_basis or "锚定已绑定合并回执" in receipt.backfill_basis
        # No fabricated evidence: original fingerprint stays empty, QA conclusions untouched.
        assert receipt.workspace_fingerprint == old["workspace_fingerprint"] == ""
        for key in (
            "merged",
            "mechanical_checks",
            "independent_qa",
            "seam_check",
            "produced_files",
            "completed_at",
            "receipt_kind",
        ):
            assert receipt.model_dump(mode="json")[key] == old[key]
        for task in (t for t in after.tasks.values() if t.group_id == gid):
            assert task.accepted_artifact_version == artifact_version
    for tid, snapshot in untouched_tasks.items():
        assert after.tasks[tid].model_dump(mode="json") == snapshot
    assert (
        after.final_report.model_dump(mode="json") if after.final_report else None
    ) == final_before

    # a-3) evidence binding check: final verification's evidence_integrity passes.
    final = await l3.run_final_verify(pid)
    final_report = final.final_report
    assert final_report is not None
    evidence_check = next(c for c in final_report.build_checks if c.name == "evidence_integrity")
    assert evidence_check.passed is True, evidence_check.detail
    assert "已绑定作品版本" in evidence_check.detail

    # d) re-running is idempotent: already-bound receipts/tasks are not modified again.
    _, _, _l2, before_second = projects.load_all(pid)
    second = l3.backfill_legacy_evidence_binding(pid)
    assert second["applied"] is False
    second_groups = {g["group_id"]: g for g in second["groups"]}
    for gid in legacy_groups:
        assert second_groups[gid]["status"] == "skipped"
        assert second_groups[gid]["legacy_receipt_indexes"] == []
        assert second_groups[gid]["rejected"] is False
    _, _, _l2, after_second = projects.load_all(pid)
    assert after_second.model_dump(mode="json") == before_second.model_dump(mode="json")


@pytest.mark.asyncio
async def test_hum06_st04_con07_backfill_rejects_tampered_snapshot_without_any_change(
    tmp_path: Path,
) -> None:
    """[HUM-06][ST-04][CON-07] 快照文件被篡改且无更晚已绑定回执覆盖时，整组 rejected 且无任何改动。"""
    settings, projects, _plugin, _llm, _l2_engine, l3, pid = _build_env(tmp_path)
    await l3.run_waves(pid, L3RunWaveRequest())
    _, _, _l2, state = projects.load_all(pid)
    _strip_legacy_binding(state, {"grp_foundation"})
    workspace = settings.workspaces_dir / pid
    snapshot_dir = settings.history_dir / pid / "grp_foundation" / "task_foundation" / "v1"
    covered: set[str] = set()
    for receipt in state.receipts:
        if receipt.group_id == "grp_foundation":
            continue
        if (
            receipt.merged
            and receipt.receipt_id
            and receipt.transaction_id
            and receipt.artifact_version > 0
        ):
            covered.update(receipt.produced_files)
    snapshot_files = sorted(
        p.relative_to(snapshot_dir).as_posix() for p in snapshot_dir.rglob("*") if p.is_file()
    )
    tampered_rel = next(rel for rel in snapshot_files if rel not in covered)
    target = workspace / tampered_rel
    target.write_bytes(target.read_bytes() + b"\n/* tampered-after-merge */\n")
    _raise_workspace_fingerprint(state, workspace)
    projects.save_l3(pid, state)

    _, _, _l2, before = projects.load_all(pid)
    before_dump = before.model_dump(mode="json")
    tampered_bytes = target.read_bytes()

    report = l3.backfill_legacy_evidence_binding(pid)
    assert report["applied"] is False
    groups = {g["group_id"]: g for g in report["groups"]}
    entry = groups["grp_foundation"]
    assert entry["rejected"] is True
    assert entry["status"] == "skipped"
    reasons = "；".join(entry["reasons"])
    assert "历史快照与当前工作区校验失败" in reasons
    assert tampered_rel in reasons
    assert "无更晚的已绑定合并回执覆盖该路径" in reasons
    assert not any(g["status"] in ("verified", "applied") for g in report["groups"])

    _, _, _l2, after = projects.load_all(pid)
    assert after.model_dump(mode="json") == before_dump
    assert target.read_bytes() == tampered_bytes
    receipt = next(
        r for r in after.receipts if r.group_id == "grp_foundation" and r.receipt_kind == "merge"
    )
    assert receipt.receipt_id == ""
    assert receipt.artifact_version == 0
    assert receipt.evidence_binding == "native"
    assert after.tasks["task_foundation"].accepted_artifact_version == 0


@pytest.mark.asyncio
async def test_hum06_st04_con07_backfill_allows_snapshot_file_superseded_by_later_bound_receipt(
    tmp_path: Path,
) -> None:
    """[HUM-06][ST-04][CON-07] 快照文件被更晚的已绑定回执 produced_files 覆盖时允许补齐。"""
    settings, projects, _plugin, _llm, _l2_engine, l3, pid = _build_env(tmp_path)
    await l3.run_waves(pid, L3RunWaveRequest())
    _, _, _l2, state = projects.load_all(pid)
    artifact_version = state.artifact_version
    _strip_legacy_binding(state, {"grp_foundation"})
    workspace = settings.workspaces_dir / pid
    snapshot_dir = settings.history_dir / pid / "grp_foundation" / "task_foundation" / "v1"
    snapshot_files = sorted(
        p.relative_to(snapshot_dir).as_posix() for p in snapshot_dir.rglob("*") if p.is_file()
    )
    later_coverage: dict[str, list[str]] = {}
    for receipt in state.receipts:
        if receipt.group_id == "grp_foundation":
            continue
        if not (
            receipt.merged
            and receipt.receipt_id
            and receipt.transaction_id
            and receipt.artifact_version > 0
        ):
            continue
        for rel in receipt.produced_files:
            later_coverage.setdefault(rel, []).append(receipt.receipt_id)
    superseded_rel = next(rel for rel in snapshot_files if rel in later_coverage)
    assert later_coverage[superseded_rel]
    target = workspace / superseded_rel
    target.write_bytes(target.read_bytes() + b"\n<!-- superseded-by-later-merge -->\n")
    _raise_workspace_fingerprint(state, workspace)
    projects.save_l3(pid, state)

    report = l3.backfill_legacy_evidence_binding(pid)
    assert report["applied"] is True
    groups = {g["group_id"]: g for g in report["groups"]}
    entry = groups["grp_foundation"]
    assert entry["status"] == "applied"
    assert entry["rejected"] is False
    superseded = {item["path"]: item for item in entry["changes"]["superseded_files"]}
    assert superseded_rel in superseded
    assert set(superseded[superseded_rel]["covered_by"]) == set(later_coverage[superseded_rel])

    _, _, _l2, after = projects.load_all(pid)
    receipt = next(
        r for r in after.receipts if r.group_id == "grp_foundation" and r.receipt_kind == "merge"
    )
    assert receipt.receipt_id.startswith("rcpt_legacy_")
    assert receipt.transaction_id.startswith("legacy_tx_")
    assert receipt.artifact_version == artifact_version
    assert receipt.evidence_binding == "backfilled"
    assert "被更晚的已绑定合并回执覆盖" in receipt.backfill_basis
    assert superseded_rel in receipt.backfill_basis
    assert after.tasks["task_foundation"].accepted_artifact_version == artifact_version


# ---------------------------------------------------------------------------
# 通用工作流：全工种统一命名契约（资产/模块/文案键/数值常量同一张表）
# ---------------------------------------------------------------------------


def _build_unified_contract_fixture(
    tmp_path: Path,
    *,
    system_rel: str,
    copy_rel: str,
    art_rel: str,
    audio_rel: str,
    art_asset: str,
    copy_key: str,
    const_name: str,
    sys_asset_ref: str,
):
    """Deterministic naming-contract fixture built purely from package specs."""
    import json
    from types import SimpleNamespace

    sandbox = tmp_path / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    (sandbox / system_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / system_rel).write_text(
        f"const {const_name} = [3, 5, 8];\n"
        f"function label() {{ return readInteractionCopy('{copy_key}'); }}\n",
        encoding="utf-8",
    )
    (sandbox / copy_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / copy_rel).write_text(
        json.dumps(
            {"title": "演示", "interaction_copy": {copy_key: "演示文案"}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (sandbox / art_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / art_rel).write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>',
        encoding="utf-8",
    )
    (sandbox / audio_rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox / audio_rel).write_bytes(b"RIFF-DEMO")
    manifest = {
        "version": "1.0",
        "assets": {
            art_asset: {
                "asset_id": art_asset,
                "path": art_rel,
                "kind": "svg",
                "label": "演示美术",
            },
            sys_asset_ref: {
                "asset_id": sys_asset_ref,
                "path": audio_rel,
                "kind": "wav",
                "label": "演示音频",
            },
            "copy_t_copy": {
                "asset_id": "copy_t_copy",
                "path": copy_rel,
                "kind": "narrative",
                "label": "演示文案",
            },
        },
    }
    (sandbox / "asset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    sys_spec = SimpleNamespace(
        task_id="t_sys", discipline="system", title="程序",
        asset_ids=[], write_scopes=[system_rel],
    )
    copy_spec = SimpleNamespace(
        task_id="t_copy", discipline="narrative", title="文案",
        asset_ids=[], write_scopes=[copy_rel],
    )
    art_spec = SimpleNamespace(
        task_id="t_art", discipline="art", title="美术",
        asset_ids=[art_asset], write_scopes=[art_rel],
    )
    audio_spec = SimpleNamespace(
        task_id="t_audio", discipline="audio", title="音频",
        asset_ids=[sys_asset_ref], write_scopes=[audio_rel],
    )
    pkg = SimpleNamespace(
        tasks=[sys_spec, copy_spec, art_spec, audio_spec],
        audio_contract=[],
        group_id="grp_contract",
        is_pilot_slice=False,
        write_scopes=["src/**", "assets/**"],
    )
    return sandbox, pkg, manifest, art_spec, copy_spec, audio_spec, sys_spec


def test_unified_naming_contract_rows_cover_copy_keys_and_constants_for_every_discipline(
    tmp_path: Path,
) -> None:
    """[命名契约][TWK-05][通用工作流] 资产/模块/文案键/数值常量进同一张表，所有工种与QA读取同一张表。"""
    from app.services.l3_engine import L3Engine

    sandbox, pkg, _manifest, *_ = _build_unified_contract_fixture(
        tmp_path,
        system_rel="src/modules/mod_demo/sys_demo.js",
        copy_rel="assets/data/mod_demo/demo_copy.json",
        art_rel="assets/svg/mod_demo/demo_art.svg",
        audio_rel="assets/audio/mod_demo/demo_cue.wav",
        art_asset="demo_panel",
        copy_key="demo_label",
        const_name="DEMO_TABLE",
        sys_asset_ref="demo_cue",
    )
    engine = object.__new__(L3Engine)

    rows = engine._artifact_naming_contract(pkg, sandbox)
    by_id = {row["asset_id"]: row for row in rows}
    assert by_id["demo_panel"]["kind"] == "svg"
    assert by_id["demo_panel"]["discipline"] == "art"
    assert by_id["demo_panel"]["task_id"] == "t_art"
    assert by_id["demo_label"]["kind"] == "copy_key"
    assert by_id["demo_label"]["discipline"] == "narrative"
    assert by_id["demo_label"]["task_id"] == "t_copy"
    assert by_id["demo_label"]["required"] == "True"
    assert "^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$" == by_id["demo_label"]["pattern"]
    assert "src/modules/mod_demo/sys_demo.js" in by_id["demo_label"]["referenced_by"]
    assert by_id["DEMO_TABLE"]["kind"] == "constant"
    assert by_id["DEMO_TABLE"]["discipline"] == "system"
    assert "DEMO_TABLE = [3, 5, 8]" in by_id["DEMO_TABLE"]["label"]
    assert "src/modules/mod_demo/sys_demo.js" == by_id["DEMO_TABLE"]["path"]

    # Every discipline (including art/copy/audio and independent QA) sees the
    # same rows: same table, same row IDs, same canonical paths.
    for discipline in ("system", "art", "narrative", "audio", "independent_qa"):
        prompt = engine._format_artifact_naming_contract_prompt(
            pkg, sandbox, discipline=discipline
        )
        assert "全工种强对齐" in prompt
        assert "demo_panel | svg | assets/svg/mod_demo/demo_art.svg" in prompt
        assert "demo_label | copy_key |" in prompt
        assert "DEMO_TABLE | constant | src/modules/mod_demo/sys_demo.js" in prompt
        assert "module:t_sys | module | src/modules/mod_demo/sys_demo.js" in prompt
        assert "交互文案读取由机械门校验" in prompt


def test_unified_naming_contract_is_derived_from_package_not_project_specific(
    tmp_path: Path,
) -> None:
    """[命名契约][通用工作流] 契约行完全由任务包/资产登记推导，换项目、换名字不需要改代码。"""
    import json

    from app.services.l3_engine import L3Engine

    sandbox, pkg, _manifest, *_ = _build_unified_contract_fixture(
        tmp_path,
        system_rel="src/modules/mod_other/sys_other.js",
        copy_rel="assets/data/mod_other/other_copy.json",
        art_rel="assets/svg/mod_other/other_art.svg",
        audio_rel="assets/audio/mod_other/other_cue.wav",
        art_asset="lantern_icon",
        copy_key="lantern_switch_hint",
        const_name="MAX_LANTERNS",
        sys_asset_ref="lantern_switch",
    )
    engine = object.__new__(L3Engine)

    rows = engine._artifact_naming_contract(pkg, sandbox)
    by_id = {row["asset_id"]: row for row in rows}
    assert by_id["lantern_icon"]["path"] == "assets/svg/mod_other/other_art.svg"
    assert by_id["lantern_switch"]["path"] == "assets/audio/mod_other/other_cue.wav"
    assert by_id["lantern_switch_hint"]["kind"] == "copy_key"
    assert "lantern_switch" in by_id["lantern_switch_hint"]["label"]
    assert by_id["MAX_LANTERNS"]["label"] == "MAX_LANTERNS = [3, 5, 8]"
    # No project-specific names leak into the table.
    joined = json.dumps(rows, ensure_ascii=False)
    for foreign in ("demo_panel", "demo_label", "DEMO_TABLE", "buy_fire_rate", "shop_panel_title"):
        assert foreign not in joined


def test_unified_naming_contract_mechanical_gate_blocks_copy_key_and_wav_row_drift(
    tmp_path: Path,
) -> None:
    """[命名契约][通用工作流] 同一张表逐行校验：文案键缺失/非法命名、WAV 未登记都在合流前拦截。"""
    import json
    from types import SimpleNamespace

    from app.services.l3_engine import L3Engine

    sandbox, pkg, manifest, _art, _copy, _audio, _sys = _build_unified_contract_fixture(
        tmp_path,
        system_rel="src/modules/mod_demo/sys_demo.js",
        copy_rel="assets/data/mod_demo/demo_copy.json",
        art_rel="assets/svg/mod_demo/demo_art.svg",
        audio_rel="assets/audio/mod_demo/demo_cue.wav",
        art_asset="demo_panel",
        copy_key="demo_label",
        const_name="DEMO_TABLE",
        sys_asset_ref="demo_cue",
    )
    # drop audio manifest entry and wav file to simulate a missing row artifact
    del manifest["assets"]["demo_cue"]
    (sandbox / "asset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    (sandbox / "assets/audio/mod_demo/demo_cue.wav").unlink()
    engine = object.__new__(L3Engine)

    def naming_check(name="asset_naming_contract"):
        checks = engine._run_mechanical_checks(
            sandbox_dir=sandbox,
            changed_files=[
                "src/modules/mod_demo/sys_demo.js",
                "assets/data/mod_demo/demo_copy.json",
                "asset_manifest.json",
            ],
            pkg=pkg,
            platform_paths=["asset_manifest.json"],
            execution_mode="real",
        )
        return next(c for c in checks if c.name == name)

    missing_wav = naming_check()
    assert missing_wav.passed is False
    assert "行 wav_asset:demo_cue 未在 asset_manifest.json 登记" in missing_wav.detail

    # restore the wav row -> naming gate passes for the intact slice
    (sandbox / "assets/audio/mod_demo/demo_cue.wav").write_bytes(b"RIFF-DEMO")
    (sandbox / "asset_manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "assets": {
                    **manifest["assets"],
                    "demo_cue": {
                        "asset_id": "demo_cue",
                        "path": "assets/audio/mod_demo/demo_cue.wav",
                        "kind": "wav",
                        "label": "演示音频",
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert naming_check().passed is True

    # system references a copy key the narrative never defined -> row-level failure
    (sandbox / "src/modules/mod_demo/sys_demo.js").write_text(
        "const DEMO_TABLE = [3, 5, 8];\n"
        "function label() { return readInteractionCopy('demo_missing'); }\n",
        encoding="utf-8",
    )
    missing_key = naming_check("slice_contract_copy_keys")
    assert missing_key.passed is False
    assert "未定义的文案键 'demo_missing'" in missing_key.detail

    # non-snake_case copy key is rejected as a naming violation
    (sandbox / "src/modules/mod_demo/sys_demo.js").write_text(
        "const DEMO_TABLE = [3, 5, 8];\n"
        "function label() { return readInteractionCopy('demoLabel'); }\n",
        encoding="utf-8",
    )
    (sandbox / "assets/data/mod_demo/demo_copy.json").write_text(
        json.dumps({"title": "演示", "interaction_copy": {"demoLabel": "演示文案"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    bad_case = naming_check("slice_contract_copy_keys")
    assert bad_case.passed is False
    assert "demoLabel" in bad_case.detail
    assert "必须为小写 snake_case" in bad_case.detail


@pytest.mark.asyncio
async def test_artifact_coverage_fanout_is_generic_contract_driven_and_fills_only_gaps() -> None:
    """[HUM-08][CON-08] 通用范式：契约单元按规范宿主分组扇出，覆盖对账以登记+实物为准，只补缺口。"""
    units = [
        ArtifactUnit(unit_id="alpha", target_path="out/a.txt"),
        ArtifactUnit(unit_id="beta", target_path="out/b.txt"),
        ArtifactUnit(unit_id="gamma", target_path="out/b.txt"),
    ]
    groups = plan_artifact_groups(units)
    assert [g.target_path for g in groups] == ["out/a.txt", "out/b.txt"]
    assert [u.unit_id for u in groups[1].units] == ["beta", "gamma"]
    assert plan_artifact_groups([ArtifactUnit(unit_id="no_path", target_path="")]) == []

    registry: dict[str, str] = {}
    files: set[str] = set()
    generated: list[str] = []

    async def generate(group: Any) -> None:
        generated.append(group.target_path)
        # 模拟一次调用只能产出一个宿主文件；生成器写该宿主并登记组内全部单元。
        files.add(group.target_path)
        for unit in group.units:
            registry[unit.unit_id] = group.target_path

    def satisfied(group: Any) -> bool:
        return artifact_group_satisfied(
            group, registered_paths=registry, file_exists=lambda rel: rel in files
        )

    remaining = await run_artifact_coverage(
        groups, is_satisfied=satisfied, generate=generate, max_rounds=1
    )
    assert remaining == []
    assert generated == ["out/a.txt", "out/b.txt"]

    # 文件实物被删除（登记仍在）视为未覆盖；下一轮只重做被破坏的组。
    files.remove("out/b.txt")
    generated.clear()
    remaining = await run_artifact_coverage(
        groups, is_satisfied=satisfied, generate=generate, max_rounds=1
    )
    assert remaining == []
    assert generated == ["out/b.txt"]

    # 登记路径与规范不一致同样视为未覆盖，生成后纠正为规范登记。
    registry["alpha"] = "out/renamed_a.txt"
    files.add("out/renamed_a.txt")
    generated.clear()
    remaining = await run_artifact_coverage(
        groups, is_satisfied=satisfied, generate=generate, max_rounds=1
    )
    assert remaining == []
    assert generated == ["out/a.txt"]
    assert registry["alpha"] == "out/a.txt"

    # 生成器没有修复缺口时返回缺口，绝不静默成功。
    async def noop(group: Any) -> None:
        return None

    files.remove("out/b.txt")
    remaining = await run_artifact_coverage(
        groups, is_satisfied=satisfied, generate=noop, max_rounds=2
    )
    assert [g.target_path for g in remaining] == ["out/b.txt"]


@pytest.mark.asyncio
async def test_twk04_twk06_system_prompt_carries_tree_scoped_task_context_only(
    tmp_path: Path,
) -> None:
    """[TWK-04][TWK-06][HUM-08] 程序任务提示只带根路径硬约束、本任务条款与
    其引用的契约条目（树形最小上下文），不得灌入同切片其他工种验收条款；
    切片级 QA 仍对照完整冻结契约审校并按文件归因。
    """
    from test_l3_pipeline import FakeLLMResult
    from app.models.l2 import AudioAssetContractItem
    from app.services.l3_engine import GeneratedCodeOutput, QAReviewOutput

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            code = (
                'window.SFX = { collect: "sfx_collect", hit: "sfx_hit", click: "sfx_click" };\n'
            )
            return FakeLLMResult(
                GeneratedCodeOutput(file_path="src/modules/core_game.js", code=code),
                model_id="coder-real",
                family="family_c",
            )
        if slot == "independent_qa":
            return FakeLLMResult(
                QAReviewOutput(passed=True, summary="程序与联动条款一致"),
                model_id="qa-real",
                family="family_q",
            )
        raise AssertionError(f"Unexpected slot in system prompt test: {slot}")

    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=handler
    )
    l2_engine.audio_contract = [
        AudioAssetContractItem(asset_id="sfx_collect", label="收集"),
        AudioAssetContractItem(asset_id="sfx_hit", label="主动命中"),
        AudioAssetContractItem(asset_id="sfx_click", label="点击"),
    ]
    # Keep only the system + deterministic audio tasks for a focused real run.
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    assert state.tasks["task_pilot_sys"].status == "merged"
    system_calls = [kwargs for slot, kwargs in llm.calls if slot == "system_code"]
    assert system_calls
    prompt = system_calls[0]["user_prompt"]
    # Root hard constraints and the task's own tree-scoped context reach the program.
    assert "沉静卡牌桌深炭金风格" in prompt
    assert "验收条款：" in prompt
    assert "权威音频资产契约" in prompt
    assert "sfx_collect" in prompt
    # Minimal context: sibling discipline clauses are NOT injected into the worker.
    assert "切片整体验收条款" not in prompt
    assert "同切片其他工种验收条款" not in prompt
    assert "所有 WAV 为 22.05kHz 非静音 PCM" not in prompt
    qa_calls = [kwargs for slot, kwargs in llm.calls if slot == "independent_qa"]
    # Whole-slice QA still receives the complete frozen contract.
    assert qa_calls and "所有 WAV 为 22.05kHz 非静音 PCM" in qa_calls[0]["user_prompt"]


@pytest.mark.asyncio
async def test_twk04_failed_attempt_only_counts_and_blocks_responsible_discipline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[TWK-04] 自动返工只重做被 QA 指到文件的工种；其他工种不增返工次数、
    不覆盖意见、不被标 blocked/merged。
    """
    from test_l3_pipeline import FakeLLMResult
    import app.services.l3_engine as l3_mod
    from app.models.engine import BuildVerifyCheck, BuildVerifyResult
    from app.models.l2 import AudioAssetContractItem
    from app.services.l3_engine import GeneratedCodeOutput, QAReviewOutput
    from app.services.runtime_acceptance import WaveReplayPlan

    qa_reviews = {"n": 0}

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            return FakeLLMResult(
                GeneratedCodeOutput(
                    file_path="src/modules/core_game.js",
                    code="window.SYS_BAD = true;\n",
                ),
                model_id="coder-real",
                family="family_c",
            )
        if slot == "independent_qa":
            qa_reviews["n"] += 1
            return FakeLLMResult(
                QAReviewOutput(
                    passed=False,
                    summary="程序缺陷",
                    defects=["src/modules/core_game.js：缺少核心玩法循环"],
                ),
                model_id="qa-real",
                family="family_q",
            )
        raise AssertionError(f"Unexpected slot in rework isolation test: {slot}")

    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=handler
    )
    # Force the HTML5 runtime-replay branch so the targeted retry accounting
    # (retry_task_ids) is exercised, and stub the headless evidence as passed
    # so the QA feedback path is reached.
    monkeypatch.setattr(
        l3_mod,
        "plan_wave_replay",
        lambda pkg: WaveReplayPlan(check_progression=True, upgrade_effects=()),
    )
    plugin.verify_build_and_replay = lambda workspace, scenarios: BuildVerifyResult(
        plugin_id="html5_web",
        passed=True,
        mode="real_headless",
        checks=[
            BuildVerifyCheck(name="runtime_gameplay_entry", passed=True, detail="ok"),
            BuildVerifyCheck(name="runtime_wave_progression", passed=True, detail="ok"),
        ],
        errors=[],
    )
    l2_engine.audio_contract = [
        AudioAssetContractItem(asset_id="sfx_collect", label="收集"),
        AudioAssetContractItem(asset_id="sfx_hit", label="主动命中"),
        AudioAssetContractItem(asset_id="sfx_click", label="点击"),
    ]
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    system_task = state.tasks["task_pilot_sys"]
    audio_task = state.tasks["task_pilot_audio"]
    assert system_task.status == "blocked" and system_task.rework_count >= 1
    assert "缺少核心玩法循环" in system_task.last_feedback
    # The deterministic audio task never reappears in system-only retries and
    # keeps its own counters/status/feedback (TWK-04 isolation).
    assert audio_task.rework_count == 0
    assert audio_task.status not in ("blocked", "rework")
    assert "核心玩法循环" not in audio_task.last_feedback
    assert audio_task.current_version == 0


# ---------------------------------------------------------------------------
# 切片冻结契约 / 结构化 QA 缺陷 / 确定性硬门（lead m03448 第二轮）
# ---------------------------------------------------------------------------


def _make_frozen_slice_contract(**overrides: Any) -> dict[str, Any]:
    """构造与 l2_engine.generate_slice_contract 相同 digest 口径的冻结契约。"""
    payload: dict[str, Any] = {
        "contract_version": 1,
        "group_id": "grp_pilot",
        "spec_version": "v1.0.0",
        "revision_id": "",
        "frozen_at": "2026-01-01T00:00:00+00:00",
        "audio_assets": [],
        "copy_keys": [],
        "numeric_constants": [],
        "file_assets": [],
        "acceptance_clauses": [],
    }
    payload.update(overrides)
    digest = hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    payload["digest"] = digest
    return payload


def test_twk04_twk06_hum02_hum08_slice_contract_digest_and_identity_validation() -> None:
    """[TWK-04][TWK-06][HUM-02][HUM-08] 冻结契约优先：无契约回退旧推导；
    合规模板通过摘要校验；内容被篡改或版本/分组/需求版本不一致必须显式失败。
    """
    engine = object.__new__(L3Engine)
    base = SimpleNamespace(
        group_id="grp_pilot",
        spec_version="v1.0.0",
        source_revision_id="",
        slice_contract=None,
    )
    assert engine._resolve_slice_contract(base) is None

    valid = _make_frozen_slice_contract()
    ok_pkg = SimpleNamespace(**{**base.__dict__, "slice_contract": valid})
    resolved = engine._resolve_slice_contract(ok_pkg)
    assert resolved is not None and resolved["digest"] == valid["digest"]

    tampered = json.loads(json.dumps(valid))
    tampered["copy_keys"] = [{"key": "hud_title", "referenced_by": "task_pilot_sys"}]
    with pytest.raises(WorkbenchError) as digest_exc:
        engine._resolve_slice_contract(
            SimpleNamespace(**{**base.__dict__, "slice_contract": tampered})
        )
    assert digest_exc.value.envelope.code == "L3_SLICE_CONTRACT_DIGEST_MISMATCH"

    wrong_group = _make_frozen_slice_contract(group_id="grp_other")
    with pytest.raises(WorkbenchError) as group_exc:
        engine._resolve_slice_contract(
            SimpleNamespace(**{**base.__dict__, "slice_contract": wrong_group})
        )
    assert group_exc.value.envelope.code == "L3_SLICE_CONTRACT_MISMATCH"

    wrong_revision = _make_frozen_slice_contract(revision_id="rev_abc")
    with pytest.raises(WorkbenchError) as rev_exc:
        engine._resolve_slice_contract(
            SimpleNamespace(**{**base.__dict__, "slice_contract": wrong_revision})
        )
    assert rev_exc.value.envelope.code == "L3_SLICE_CONTRACT_MISMATCH"


@pytest.mark.asyncio
async def test_twk04_twk06_hum02_frozen_slice_contract_drives_producer_and_qa_prompts(
    tmp_path: Path,
) -> None:
    """[TWK-04][TWK-06][HUM-02] 冻结契约是唯一真相源：生产提示只取本任务
    最小上下文（摘要、自身编号条款、引用资产路径），独立 QA 取完整冻结契约。
    """
    from test_l3_pipeline import FakeLLMResult
    from app.services.l3_engine import GeneratedCodeOutput, QAReviewOutput

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            return FakeLLMResult(
                GeneratedCodeOutput(
                    file_path="src/modules/core_game.js",
                    code="window.GAME = { started: true };\n",
                ),
                model_id="coder-real",
                family="family_c",
            )
        if slot == "independent_qa":
            return FakeLLMResult(
                QAReviewOutput(passed=True, summary="冻结契约一致"),
                model_id="qa-real",
                family="family_q",
            )
        raise AssertionError(f"Unexpected slot in frozen contract test: {slot}")

    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=handler
    )
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    contract = _make_frozen_slice_contract(
        audio_assets=[
            {
                "asset_id": aid,
                "path": f"assets/audio/{aid}.wav",
                "kind": "sfx",
                "label": f"音效 {aid}",
            }
            for aid in ("sfx_collect", "sfx_hit", "sfx_click")
        ],
        file_assets=[
            {
                "asset_id": "core_game",
                "path": "src/modules/core_game.js",
                "kind": "js",
                "label": "核心程序",
            }
        ],
        acceptance_clauses=[
            {
                "id": "ac_task_pilot_sys_1",
                "discipline": "system",
                "text": "冻结条款：星核收集计数必须可核对",
            },
            {
                "id": "ac_task_pilot_audio_1",
                "discipline": "audio",
                "text": "冻结音频条款：WAV 必须为非静音 PCM",
            },
        ],
    )
    pilot.slice_contract = contract
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    assert state.tasks["task_pilot_sys"].status == "merged"
    assert state.tasks["task_pilot_audio"].status == "merged"
    system_prompts = [
        kwargs["user_prompt"] for slot, kwargs in llm.calls if slot == "system_code"
    ]
    assert system_prompts
    for prompt in system_prompts:
        assert "【本任务最小上下文（树形裁剪 · 切片契约摘要）】" in prompt
        assert "digest=" + contract["digest"] in prompt
        assert "- [ac_task_pilot_sys_1] (system) 冻结条款：星核收集计数必须可核对" in prompt
        assert "assets/audio/sfx_collect.wav" in prompt
        assert "冻结文案键" in prompt
        # 树形裁剪：兄弟工种条款与完整切片契约不进入生产提示
        assert "【切片冻结契约（唯一真相源 · 全工种与验收唯一口径）】" not in prompt
        assert "冻结音频条款：WAV 必须为非静音 PCM" not in prompt
        assert "ac_task_pilot_audio_1" not in prompt
    qa_prompts = [
        kwargs["user_prompt"] for slot, kwargs in llm.calls if slot == "independent_qa"
    ]
    assert qa_prompts
    for prompt in qa_prompts:
        assert "【切片冻结契约（唯一真相源 · 全工种与验收唯一口径）】" in prompt
        assert "digest=" + contract["digest"] in prompt
        assert "冻结条款：星核收集计数必须可核对" in prompt
        assert "冻结音频条款：WAV 必须为非静音 PCM" in prompt


@pytest.mark.asyncio
async def test_hum02_hum08_con07_tampered_frozen_contract_fails_loudly_without_fake_running(
    tmp_path: Path,
) -> None:
    """[HUM-02][HUM-08][CON-07] 已冻结契约被篡改时不得静默继续生产，
    必须在调用模型之前显式失败，且失败后不得把 L3 留在假的 RUNNING 运行态。
    """
    from test_l3_pipeline import FakeLLMResult
    from app.services.l3_engine import GeneratedCodeOutput

    async def handler(slot: str, **kwargs: Any) -> Any:
        raise AssertionError("contract validation must happen before model calls")

    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=handler
    )
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    contract = _make_frozen_slice_contract(
        audio_assets=[
            {
                "asset_id": aid,
                "path": f"assets/audio/{aid}.wav",
                "kind": "sfx",
                "label": aid,
            }
            for aid in ("sfx_collect", "sfx_hit", "sfx_click")
        ]
    )
    # 冻结后有人偷偷改了契约内容但没有重算摘要：L3 必须拒绝而不是照单执行。
    contract["acceptance_clauses"] = [
        {"id": "ac_evil_1", "discipline": "system", "text": "被篡改的条款"}
    ]
    pilot.slice_contract = contract
    projects.save_l2(pid, l2_state)

    with pytest.raises(WorkbenchError) as exc:
        await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())
    assert exc.value.envelope.code == "L3_SLICE_CONTRACT_DIGEST_MISMATCH"
    assert llm.calls == []

    _, _, _, after = projects.load_all(pid)
    assert after.status != "RUNNING" or bool(getattr(after, "recovery", None))
    # 读取状态时对账后不得显示为正常运行/自动推进。
    fresh = l3.get_state(pid)
    assert fresh.status != "RUNNING"


def _seed_mechanical_sandbox(
    tmp_path: Path,
    *,
    extra_file_assets: list[dict[str, Any]] | None = None,
    narrative_copy: dict[str, str] | None = None,
) -> dict[str, Any]:
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2], pilot.tasks[3]]
    narrative_spec = pilot.tasks[2]
    audio_spec = pilot.tasks[1]
    narrative_rel = "data/narrative/pilot_copy.json"
    file_assets = [
        {"asset_id": "index_entry", "path": "index.html", "kind": "html", "label": "试玩入口"},
        {"asset_id": "core_game", "path": "src/modules/core_game.js", "kind": "js", "label": "核心程序"},
        {
            "asset_id": l3._narrative_asset_id(narrative_spec),
            "path": narrative_rel,
            "kind": "narrative",
            "label": "核心文案",
        },
    ] + list(extra_file_assets or [])
    contract = _make_frozen_slice_contract(
        audio_assets=[
            {
                "asset_id": aid,
                "path": f"assets/audio/{aid}.wav",
                "kind": "sfx",
                "label": aid,
            }
            for aid in ("sfx_collect", "sfx_hit", "sfx_click")
        ],
        copy_keys=[
            {"key": "hud_title", "referenced_by": "task_pilot_sys", "text": "夜海灯塔"},
            {"key": "hud_hint", "referenced_by": "task_pilot_sys", "text": "收集星核"},
        ],
        numeric_constants=[
            {"name": "CORE_HP", "value": "100", "unit": "点", "source": "task_pilot_sys"}
        ],
        file_assets=file_assets,
    )
    pilot.slice_contract = contract
    projects.save_l2(pid, l2_state)
    pkg = l2_engine.build_wave_task_package(pid, "grp_pilot")
    assert pkg.audio_contract is not None

    sandbox = tmp_path / "mech_sandbox"
    (sandbox / "src" / "modules").mkdir(parents=True)
    (sandbox / "data" / "narrative").mkdir(parents=True)
    (sandbox / "index.html").write_text(
        '<!doctype html><html><head></head><body>'
        '<script src="src/modules/core_game.js"></script></body></html>\n',
        encoding="utf-8",
    )
    core_rel = "src/modules/core_game.js"
    (sandbox / core_rel).write_text(
        'const CORE_HP = 100;\n'
        'function title(narrative) { return narrative.interaction_copy.hud_title; }\n'
        'const assets = { cue: "sfx_collect", unused: "sfx_unused" };\n'
        'function chosenCue() { return assets.cue; }\n'
        'function play(game, id) { game.playSound(id); }\n'
        'window.GAME = { hp: CORE_HP, collect(game) { play(game, chosenCue()); }, title };\n',
        encoding="utf-8",
    )
    (sandbox / narrative_rel).write_text(
        json.dumps(
            {"interaction_copy": narrative_copy or {"hud_title": "夜海灯塔", "hud_hint": "收集星核"}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    from app.services.l3_engine import update_manifest_entry
    from app.models.l3 import TaskExecutionRecord

    update_manifest_entry(
        sandbox / "asset_manifest.json",
        l3._narrative_asset_id(narrative_spec),
        narrative_rel,
        "narrative",
        "核心文案",
    )
    rec = TaskExecutionRecord(
        task_id="task_pilot_audio",
        group_id="grp_pilot",
        discipline="audio",
        title="核心 WAV 音效",
        status="running",
    )
    l3._produce_audio_assets(sandbox, pkg, audio_spec, rec)
    audio_paths = [f"assets/audio/{aid}.wav" for aid in ("sfx_collect", "sfx_hit", "sfx_click")]
    changed = [core_rel, narrative_rel, *audio_paths]
    return {
        "engine": l3,
        "pkg": pkg,
        "sandbox": sandbox,
        "changed": changed,
        "core_rel": core_rel,
        "narrative_rel": narrative_rel,
        "tmp_path": tmp_path,
    }


def test_svg_structure_routes_only_the_invalid_file_to_art_alongside_audio(tmp_path: Path) -> None:
    fixture = _seed_mechanical_sandbox(tmp_path)
    engine, package, sandbox = fixture["engine"], fixture["pkg"], fixture["sandbox"]
    _, projects, _, _, _, _, project_id = _build_env(tmp_path / "art")
    art = next(task for task in _nodes(projects, project_id)["grp_pilot"].tasks if task.discipline == "art")
    bad_path = "assets/svg/scene/character.svg"
    good_path = "assets/svg/menu/character.svg"
    owners = [
        art.model_copy(update={"task_id": "scene_art", "asset_ids": [], "write_scopes": [bad_path]}),
        art.model_copy(update={"task_id": "menu_art", "asset_ids": [], "write_scopes": [good_path]}),
    ]
    package.tasks.extend(owners)
    for path in [bad_path, good_path]:
        file = sandbox / path
        file.parent.mkdir(parents=True, exist_ok=True)
        circle = '<circle r="1" r="2"/>' if path == bad_path else '<circle r="1"/>'
        file.write_text(f'<svg viewBox="0 0 10 10">\n{circle}</svg>', encoding="utf-8")
    (sandbox / "assets/audio/sfx_collect.wav").unlink()
    changed = [bad_path, good_path]
    defects = engine._collect_deterministic_defects(
        sandbox_dir=sandbox, changed_files=changed, pkg=package, execution_mode="mock",
    )
    active = [(task, TaskExecutionRecord(
        task_id=task.task_id, group_id=task.group_id, discipline=task.discipline, title=task.title,
    ), True) for task in package.tasks]
    rows, addressed = engine._attribute_structured_defects(
        defects=[d for d in defects if d["kind"] in ("svg_structure", "missing_asset_file")],
        active_tasks=active, contract=package.slice_contract, changed_files=changed,
    )
    svg = next(row for row in rows if row["kind"] == "svg_structure")
    assert svg["file"] == bad_path and "line 2" in svg["evidence"]
    assert svg["owner_task_ids"] == ["scene_art"]
    assert addressed == {"scene_art", next(t.task_id for t in package.tasks if t.discipline == "audio")}
    checks = engine._run_mechanical_checks(
        sandbox_dir=sandbox, changed_files=changed, pkg=package, platform_paths=[], execution_mode="mock",
    )
    result = next(check for check in checks if check.name == "svg_structure_check")
    assert not result.passed and bad_path in result.detail and good_path not in result.detail


def test_twk04_twk06_con07_frozen_slice_contract_mechanical_gates_are_deterministic(
    tmp_path: Path,
) -> None:
    """[TWK-04][TWK-06][CON-07] 合流前的确定性硬门逐项可判：冻结资产/文案键/数值/
    入口可加载/音效注册必须由机械检查直接给出结论与证据，而不是依赖 LLM 自述。
    """
    fx = _seed_mechanical_sandbox(tmp_path)
    l3 = fx["engine"]
    pkg = fx["pkg"]
    sandbox: Path = fx["sandbox"]
    changed = fx["changed"]

    def run(use_pkg: Any = None, files: list[str] | None = None) -> dict[str, Any]:
        checks = l3._run_mechanical_checks(
            sandbox_dir=sandbox,
            changed_files=changed if files is None else files,
            pkg=pkg if use_pkg is None else use_pkg,
            platform_paths=[],
            execution_mode="real",
        )
        return {c.name: c for c in checks}

    baseline = run()
    for name in (
        "slice_contract_copy_keys",
        "slice_contract_audio_registry",
        "slice_contract_svg_registry",
        "slice_contract_file_assets",
        "slice_contract_numeric_consistency",
        "slice_contract_entry_loadable",
    ):
        assert name in baseline, f"missing deterministic gate: {name}"
        assert baseline[name].passed is True, f"{name}: {baseline[name].detail}"
    assert baseline["js_or_script_syntax"].passed is True

    core_path = sandbox / fx["core_rel"]
    original_core = core_path.read_text(encoding="utf-8")

    # 1) 程序引用了未在冻结音频契约 / asset_manifest 登记的音频 ID。
    core_path.write_text(original_core.replace("sfx_collect", "sfx_ghost"), encoding="utf-8")
    checks = run()
    assert checks["slice_contract_audio_registry"].passed is False
    assert "sfx_ghost" in checks["slice_contract_audio_registry"].detail
    assert "调用 playSound" in checks["slice_contract_audio_registry"].detail
    assert "sfx_unused" not in checks["slice_contract_audio_registry"].detail
    core_path.write_text(original_core + 'window.AssetLoader.getImage("asset_missing_image");\n', encoding="utf-8")
    assert "asset_missing_image" in run()["slice_contract_file_assets"].detail
    core_path.write_text(original_core, encoding="utf-8")

    # 2) 叙事资源缺键、多键和改写原文都归给叙事。
    nar_path = sandbox / fx["narrative_rel"]
    original_nar = nar_path.read_text(encoding="utf-8")
    nar_path.write_text(
        json.dumps({"title": "保留标题", "interaction_copy": {"hud_title": "改写", "action_started": "表外"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    checks = run()
    assert checks["slice_contract_copy_keys"].passed is False
    assert all(key in checks["slice_contract_copy_keys"].detail for key in ("hud_hint", "hud_title", "action_started"))
    core_path.write_text(original_core + (
        'emit("action_started");\n'
        'function caption(game, key) { return game.readInteractionCopy(key); }\n'
        'caption(game, "hudHint");\n'
    ), encoding="utf-8")
    defects = l3._collect_copy_defects(pkg, sandbox, pkg.slice_contract)
    projection, reading = defects
    assert projection["kind"] == "copy_projection"
    assert reading["kind"] == "unregistered_copy_key"
    assert reading["owner_task_id"] == "task_pilot_sys"
    assert "'hudHint' 改为冻结键 'hud_hint'" in reading["evidence"]
    assert "第 9 行调用 caption" in reading["evidence"]
    projection["owner_task_ids"] = [projection["owner_task_id"]]
    _, repaired = l3._apply_naming_autorepairs(sandbox_dir=sandbox, pkg=pkg, rows=defects)
    assert repaired == [projection]
    assert json.loads(nar_path.read_text(encoding="utf-8")) == {
        "title": "保留标题",
        "interaction_copy": json.loads(original_nar)["interaction_copy"],
    }
    assert [row["kind"] for row in l3._collect_copy_defects(pkg, sandbox, pkg.slice_contract)] == ["unregistered_copy_key"]
    nar_path.write_text(original_nar, encoding="utf-8")
    branch_copy = original_core + (
        'function choose(ready) { if (ready) return "hud_title"; return "hud_hint"; }\n'
        'function show(state) { let key; if (state.visible) key = choose(state.ready); '
        'else key = "hud_title"; copyText(key); }\n'
    )
    core_path.write_text(branch_copy, encoding="utf-8")
    assert run()["slice_contract_copy_keys"].passed
    core_path.write_text(branch_copy.replace('return "hud_hint"', 'return "hud_external"'), encoding="utf-8")
    [bad_branch] = l3._collect_copy_defects(pkg, sandbox, pkg.slice_contract)
    assert bad_branch["kind"] == "unregistered_copy_key" and "hud_external" in bad_branch["evidence"]

    # 3) 跨越工种共享的数值常量被改写。
    core_path.write_text(original_core.replace("CORE_HP = 100;", "CORE_HP = 80;"), encoding="utf-8")
    checks = run()
    assert checks["slice_contract_numeric_consistency"].passed is False
    assert "CORE_HP" in checks["slice_contract_numeric_consistency"].detail
    assert "80" in checks["slice_contract_numeric_consistency"].detail
    core_path.write_text(original_core, encoding="utf-8")

    # 4) 冻结契约声明的交付文件缺失。
    missing_contract = _make_frozen_slice_contract(
        audio_assets=[
            {"asset_id": aid, "path": f"assets/audio/{aid}.wav", "kind": "sfx", "label": aid}
            for aid in ("sfx_collect", "sfx_hit", "sfx_click")
        ],
        copy_keys=[
            {"key": "hud_title", "referenced_by": "task_pilot_sys", "text": "夜海灯塔"},
            {"key": "hud_hint", "referenced_by": "task_pilot_sys", "text": "收集星核"},
        ],
        numeric_constants=[
            {"name": "CORE_HP", "value": "100", "unit": "点", "source": "task_pilot_sys"}
        ],
        file_assets=[
            {"asset_id": "index_entry", "path": "index.html", "kind": "html", "label": "试玩入口"},
            {"asset_id": "core_game", "path": "src/modules/core_game.js", "kind": "js", "label": "核心程序"},
            {"asset_id": "copy_narrative", "path": fx["narrative_rel"], "kind": "narrative", "label": "核心文案"},
            {"asset_id": "missing_data", "path": "data/missing.json", "kind": "data", "label": "缺失文件"},
        ],
    )
    missing_pkg = pkg.model_copy(update={"slice_contract": missing_contract})
    checks = run(use_pkg=missing_pkg)
    assert checks["slice_contract_file_assets"].passed is False
    assert "data/missing.json" in checks["slice_contract_file_assets"].detail

    # 5) 试玩入口引用不存在的本地脚本资源。
    index_path = sandbox / "index.html"
    original_index = index_path.read_text(encoding="utf-8")
    index_path.write_text(
        original_index.replace("</head>", '<script src="src/modules/missing.js"></script></head>'),
        encoding="utf-8",
    )
    checks = run()
    assert checks["slice_contract_entry_loadable"].passed is False
    assert "src/modules/missing.js" in checks["slice_contract_entry_loadable"].detail
    index_path.write_text(original_index, encoding="utf-8")

    # 6) JS 文件语法损坏必须被确定性门拦截。
    core_path.write_text("function broken( {\n", encoding="utf-8")
    checks = run()
    assert checks["js_or_script_syntax"].passed is False
    core_path.write_text(original_core, encoding="utf-8")

    # 恢复后所有硬门重新通过（故障隔离、对账可恢复）。
    restored = run()
    assert all(restored[name].passed for name in baseline), {
        name: restored[name].detail for name in baseline if not restored[name].passed
    }


def test_registered_gallery_art_requires_module_to_use_loader_and_canvas_draw(tmp_path: Path) -> None:
    """[CON-07] 有登记 SVG/图像实物的项目，程序模块必须接入 AssetLoader.getImage
    与 Canvas drawImage；空 manifest 的纯逻辑项目不触发此门。"""
    fixture = _seed_mechanical_sandbox(tmp_path)
    engine, package, sandbox = fixture["engine"], fixture["pkg"], fixture["sandbox"]
    package = package.model_copy(update={"module_format": "classic_global"})
    changed = fixture["changed"]
    baseline = {c.name: c for c in engine._run_mechanical_checks(
        sandbox_dir=sandbox, changed_files=changed, pkg=package, platform_paths=[], execution_mode="real",
    )}
    assert "asset_visual_binding" not in baseline

    art_path = "assets/svg/demo_pack/01-DEMO_CARD.svg"
    art_file = sandbox / art_path
    art_file.parent.mkdir(parents=True, exist_ok=True)
    art_file.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32"/></svg>',
        encoding="utf-8",
    )
    manifest_path = sandbox / "asset_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.setdefault("assets", {})["DEMO_CARD"] = {
        "asset_id": "DEMO_CARD", "path": art_path, "kind": "svg", "label": "画廊示例实物",
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    failed = {c.name: c for c in engine._run_mechanical_checks(
        sandbox_dir=sandbox, changed_files=changed, pkg=package, platform_paths=[], execution_mode="real",
    )}
    binding = failed["asset_visual_binding"]
    assert not binding.passed
    assert fixture["core_rel"] in binding.detail
    assert "getImage/drawImage" in binding.detail
    assert "DEMO_CARD" in binding.detail

    core_path = sandbox / fixture["core_rel"]
    original_core = core_path.read_text(encoding="utf-8")
    core_path.write_text(
        original_core
        + '\n// gallery binding: await window.AssetLoader.getImage("DEMO_CARD"); ctx.drawImage(img, 0, 0);\n',
        encoding="utf-8",
    )
    passed = {c.name: c for c in engine._run_mechanical_checks(
        sandbox_dir=sandbox, changed_files=changed, pkg=package, platform_paths=[], execution_mode="real",
    )}
    assert passed["asset_visual_binding"].passed, passed["asset_visual_binding"].detail
    assert "1 个登记图像/SVG 实物" in passed["asset_visual_binding"].detail


@pytest.mark.asyncio
async def test_twk04_twk08_structured_qa_defect_only_redoes_responsible_discipline_real(
    tmp_path: Path,
) -> None:
    """[TWK-04][TWK-08] real 非 replay 分支同样只按结构化缺陷的文件归因重做责任工种，
    其他工种版本、返工计数与反馈保持不变；重做推进旧工程时必须带上 QA 缺陷证据。
    """
    from test_l3_pipeline import FakeLLMResult
    from app.services.l3_engine import (
        GeneratedCodeOutput,
        GeneratedCodePatch,
        QADefectItem,
        QAReviewOutput,
    )

    qa_calls = {"count": 0}

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            return FakeLLMResult(
                GeneratedCodePatch(edits=[{"before": "started: true", "after": "started: true, hp: 100"}])
                if kwargs["schema"] is GeneratedCodePatch
                else GeneratedCodeOutput(
                    file_path="src/modules/core_game.js",
                    code='const unused = "asset_unused";\nwindow.GAME = { started: true };\n',
                ),
                model_id="coder-real",
                family="family_c",
            )
        if slot == "independent_qa":
            qa_calls["count"] += 1
            if qa_calls["count"] == 1:
                return FakeLLMResult(
                    QAReviewOutput(
                        passed=False,
                        summary="程序缺陷",
                        defects=[
                            QADefectItem(
                                file="src/modules/core_game.js",
                                requirement_id="ac_task_pilot_sys_1",
                                severity="error",
                                evidence="缺少核心玩法循环",
                                code_excerpt="window.GAME = { started: true };",
                            ),
                            QADefectItem(
                                severity="warning",
                                evidence="试听待确认，不进入程序返工",
                            )
                        ],
                    ),
                    model_id="qa-real",
                    family="family_q",
                )
            return FakeLLMResult(
                QAReviewOutput(passed=False, summary="只剩试听提示", defects=[
                    QADefectItem(severity="warning", evidence="音色等待人工试听"),
                    QADefectItem(
                        file="assets/audio/sfx_collect.wav", requirement_id="ac_audio_listening",
                        evidence="WAV 峰值偏低", evidence_kind="audio_measurement",
                    ),
                    QADefectItem(
                        file="src/modules/core_game.js", requirement_id="ac_task_pilot_sys_1",
                        evidence="未登记资产 ID asset_unused",
                        code_excerpt='const unused = "asset_unused";',
                    ),
                    QADefectItem(
                        file="src/modules/core_game.js", requirement_id="ac_audio_listening",
                        evidence="按代码推测声音强度不足", code_excerpt='const unused = "asset_unused";',
                    ),
                    QADefectItem(file="src/modules/core_game.js", evidence="没有可引用的条款或代码证据"),
                ]),
                model_id="qa-real",
                family="family_q",
            )
        raise AssertionError(f"Unexpected slot in structured QA test: {slot}")

    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=handler
    )
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    pilot.slice_contract = _make_frozen_slice_contract(
        audio_assets=[
            {
                "asset_id": aid,
                "path": f"assets/audio/{aid}.wav",
                "kind": "sfx",
                "label": aid,
            }
            for aid in ("sfx_collect", "sfx_hit", "sfx_click")
        ],
        file_assets=[
            {
                "asset_id": "core_game",
                "path": "src/modules/core_game.js",
                "kind": "js",
                "label": "核心程序",
            }
        ],
        acceptance_clauses=[
            {
                "id": "ac_task_pilot_sys_1",
                "discipline": "system",
                "text": "核心玩法循环必须可运行并可核对",
            },
            {"id": "ac_audio_listening", "discipline": "audio", "text": "三档提示音听感可辨。"},
        ],
    )
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    system_task = state.tasks["task_pilot_sys"]
    audio_task = state.tasks["task_pilot_audio"]
    assert system_task.status == "merged"
    assert system_task.rework_count == 1
    assert "缺少核心玩法循环" in system_task.last_feedback
    assert audio_task.status == "merged"
    assert audio_task.rework_count == 0
    assert "缺少核心玩法循环" not in audio_task.last_feedback
    system_prompts = [
        kwargs["user_prompt"] for slot, kwargs in llm.calls if slot == "system_code"
    ]
    assert len(system_prompts) == 2
    assert "缺少核心玩法循环" in system_prompts[1]
    assert "试听待确认，不进入程序返工" not in system_prompts[1]
    assert "音色等待人工试听" in state.receipts[-1].independent_qa.warnings
    assert any("峰值偏低" in warning for warning in state.receipts[-1].independent_qa.warnings)
    assert any("asset_unused" in warning for warning in state.receipts[-1].independent_qa.warnings)
    assert any("声音强度不足" in warning for warning in state.receipts[-1].independent_qa.warnings)
    assert any("没有可引用的条款" in warning for warning in state.receipts[-1].independent_qa.warnings)
    assert not state.receipts[-1].technical_block
    qa_prompts = [
        kwargs["user_prompt"] for slot, kwargs in llm.calls if slot == "independent_qa"
    ]
    assert len(qa_prompts) == 2
    assert "ac_task_pilot_sys_1" in qa_prompts[0]
    qa_sys_prompts = [
        kwargs["system_prompt"] for slot, kwargs in llm.calls if slot == "independent_qa"
    ]
    assert len(qa_sys_prompts) == 2
    assert "结构化缺陷" in qa_sys_prompts[0]
    assert "requirement_id" in qa_sys_prompts[0]
    assert "evidence" in qa_sys_prompts[0]


@pytest.mark.asyncio
async def test_twk04_con07_naming_only_defect_gets_repair_list_without_human_adjudication(
    tmp_path: Path,
) -> None:
    """[TWK-04][CON-07] 纯命名类问题（未登记音频 ID 等）只生成命名修复清单定向重做，
    不熔断、不升人工裁决；其他工种不被重做，修复后正常合流。
    """
    from test_l3_pipeline import FakeLLMResult
    from app.models.l2 import AudioAssetContractItem
    from app.services.l3_engine import GeneratedCodeOutput, QAReviewOutput

    code_outputs = iter(
        [
            'window.GAME = { collect(game) { game.playSound("sfx_ghost"); } };\n',
            'window.GAME = { collect(game) { game.playSound("sfx_collect"); }, started: true };\n',
        ]
    )

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            return FakeLLMResult(
                GeneratedCodeOutput(
                    file_path="src/modules/core_game.js", code=next(code_outputs)
                ),
                model_id="coder-real",
                family="family_c",
            )
        if slot == "independent_qa":
            return FakeLLMResult(
                QAReviewOutput(passed=True, summary="命名修复后可用"),
                model_id="qa-real",
                family="family_q",
            )
        raise AssertionError(f"Unexpected slot in naming repair test: {slot}")

    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=handler
    )
    l2_engine.audio_contract = [
        AudioAssetContractItem(asset_id="sfx_collect", label="收集"),
        AudioAssetContractItem(asset_id="sfx_hit", label="主动命中"),
        AudioAssetContractItem(asset_id="sfx_click", label="点击"),
    ]
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    system_task = state.tasks["task_pilot_sys"]
    audio_task = state.tasks["task_pilot_audio"]
    assert system_task.status == "merged"
    assert system_task.rework_count == 1
    assert "sfx_ghost" in system_task.last_feedback
    assert audio_task.status == "merged"
    assert audio_task.rework_count == 0
    assert state.status != "BLOCKED"
    receipts = state.receipts or []
    assert receipts
    assert receipts[-1].circuit_breaker_tripped is False
    events = projects.list_events(pid, limit=200).items
    kinds = [e.kind for e in events]
    assert "l3_naming_repair" in kinds
    assert "l3_circuit_breaker" not in kinds
    system_prompts = [
        kwargs["user_prompt"] for slot, kwargs in llm.calls if slot == "system_code"
    ]
    assert len(system_prompts) == 2
    assert "命名修复清单" in system_prompts[1]
    assert "sfx_ghost" in system_prompts[1]


@pytest.mark.asyncio
async def test_technical_copy_block_is_visible_and_cleared_by_explicit_retry(tmp_path: Path) -> None:
    from app.services.l2_engine import L2Engine
    from app.services.l3_engine import GeneratedCodeOutput, GeneratedCodePatch, QAReviewOutput
    from test_l3_pipeline import FakeLLMResult

    fixed = False
    system_calls = 0

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            nonlocal system_calls
            system_calls += 1
            code = (
                'window.GAME = { started: true, action: "internal_action" };'
                if fixed else (
                    "\n" * system_calls
                    + "function caption(game, key) { return game.readInteractionCopy(key); }\n"
                    + 'window.GAME = { title: caption(game, "internal_action") };'
                )
            )
            assert "readInteractionCopy" in kwargs["user_prompt"]
            if kwargs["schema"] is GeneratedCodePatch:
                before = 'window.GAME = { title: caption(game, "internal_action") };'
                after = (
                    'window.GAME = { started: true, action: "internal_action" };'
                    if fixed else '// 移动调用行号\n' + before
                )
                edits = [{"before": before, "after": after}]
                if fixed:
                    edits.append({"before": "function caption(game, key) { return game.readInteractionCopy(key); }\n", "after": ""})
                return FakeLLMResult(
                    GeneratedCodePatch(edits=edits),
                    model_id="coder-test", family="family_c",
                )
            return FakeLLMResult(
                GeneratedCodeOutput(file_path="src/modules/core_game.js", code=code),
                model_id="coder-test", family="family_c",
            )
        if slot == "independent_qa":
            return FakeLLMResult(
                QAReviewOutput(passed=True, summary="通过"), model_id="qa-test", family="family_q",
            )
        raise AssertionError(slot)

    settings, projects, _, llm, fake_l2, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=handler,
    )
    scheduler = L2Engine(
        settings, l3.db, l3.event_bus, l3.locks, projects, llm, None, l3.plugins, None,
    )
    fake_l2.ingest_l3_receipt = scheduler.ingest_l3_receipt
    _, _, l2, _ = projects.load_all(pid)
    l2.budget.unlimited_authorized = True
    l2.slice_inspect_mode = "direct_passthrough"
    l2.nodes[0].status = "merged"
    pilot = next(node for node in l2.nodes if node.is_pilot_slice)
    pilot.status = "ready"
    pilot.tasks = [task for task in pilot.tasks if task.discipline == "system"]
    pilot.slice_contract = _make_frozen_slice_contract()
    projects.save_l2(pid, l2)

    blocked = await l3.rerun_group(pid, pilot.node_id, L3RerunGroupRequest())
    assert blocked.status == "BLOCKED"
    assert blocked.receipts[-1].technical_block == "naming_repair_exhausted"
    assert blocked.receipts[-1].model_copy(update={"technical_block": ""}).is_technical_block
    assert not blocked.receipts[-1].circuit_breaker_tripped
    assert _nodes(projects, pid)[pilot.node_id].status == "blocked"
    assert pilot.node_id not in {pkg.group_id for pkg in scheduler.next_ready_wave_packages(pid)}
    overview = projects.get_overview(pid)
    assert not overview.is_running
    (attention,) = overview.attention_items
    assert attention.kind == "l3_technical_block"
    assert attention.payload["group_id"] == pilot.node_id
    assert attention.payload["retry_available"] is True
    assert any("internal_action" in check for check in attention.payload["failed_checks"])
    assert any("同一文案读取问题再次出现" in check for check in attention.payload["failed_checks"])
    assert system_calls == 2
    saved = settings.history_dir / pid / "rework" / blocked.receipts[-1].failed_candidate_id
    assert "移动调用行号" in (saved / "files" / "src/modules/core_game.js").read_text(encoding="utf-8")
    system_prompts = [kwargs["user_prompt"] for slot, kwargs in llm.calls if slot == "system_code"]
    assert "调用 caption" in system_prompts[-1]

    fixed = True
    recovered = await l3.rerun_group(pid, pilot.node_id, L3RerunGroupRequest())
    assert recovered.receipts[-1].merged, recovered.receipts[-1].error_summary
    assert _nodes(projects, pid)[pilot.node_id].status == "merged"
    assert all(item.kind != "l3_technical_block" for item in projects.get_overview(pid).attention_items)


@pytest.mark.asyncio
async def test_runtime_rework_checks_previously_passing_behavior_on_each_patch(tmp_path: Path) -> None:
    from app.models.engine import BuildVerifyCheck, BuildVerifyResult
    from app.services.l3_engine import GeneratedCodeOutput, GeneratedCodePatch, QAReviewOutput
    from test_l3_pipeline import FakeLLMResult

    rel = "src/modules/core_game.js"
    observed: list[str] = []

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "independent_qa":
            assert len(observed) == 3
            return FakeLLMResult(QAReviewOutput(passed=True, summary="通过"), model_id="reviewer", family="review")
        if kwargs["schema"] is GeneratedCodeOutput:
            data = GeneratedCodeOutput(file_path=rel, code='window.GAME = { state: "baseline" };')
        elif len(observed) == 1:
            data = GeneratedCodePatch(edits=[{"before": '"baseline"', "after": '"regressed"'}])
        else:
            assert "已通过的运行断言" in kwargs["user_prompt"]
            assert "持有道具" in kwargs["user_prompt"]
            data = GeneratedCodePatch(edits=[{"before": '"regressed"', "after": '"fixed"'}])
        return FakeLLMResult(data, model_id="producer", family="code")

    settings, projects, plugin, _, _, l3, pid = _build_env(tmp_path, execution_mode="real", llm_handler=handler)

    def verify(workspace: Path, scenarios: list[dict[str, Any]]) -> BuildVerifyResult:
        assert scenarios[0]["kind"] == "acceptance_replay"
        source = (workspace / rel).read_text(encoding="utf-8")
        state = next(name for name in ("baseline", "regressed", "fixed") if name in source)
        observed.append(state)
        checks = [
            BuildVerifyCheck(name="runtime_scenario:pickup:1", passed=state != "regressed", detail="持有道具"),
            BuildVerifyCheck(name="runtime_scenario:pickup:2", passed=state != "baseline", detail="道具可使用"),
        ]
        return BuildVerifyResult(plugin_id="html5_web", passed=all(check.passed for check in checks),
                                 mode="real_headless", checks=checks)

    plugin.verify_build_and_replay = verify
    _, _, l2, _ = projects.load_all(pid)
    pilot = next(node for node in l2.nodes if node.is_pilot_slice)
    pilot.tasks = [task for task in pilot.tasks if task.discipline == "system"]
    pilot.slice_contract = _make_frozen_slice_contract(runtime_scenarios=[{
        "scenario_id": "pickup", "title": "道具验收", "target_req_ids": ["REQ_PICKUP"],
        "runtime_steps": [
            {"op": "assert", "path": field, "comparison": "eq", "expected": True,
             "criterion": clause, "requirement_id": "REQ_PICKUP"}
            for field, clause in (("has_item", "持有道具"), ("can_use", "道具可使用"))
        ],
    }])
    projects.save_l2(pid, l2)
    result = await l3.rerun_group(pid, pilot.node_id, L3RerunGroupRequest())
    assert result.receipts[-1].merged, result.receipts[-1].error_summary
    assert observed == ["baseline", "regressed", "fixed"]
    retained = list((settings.history_dir / pid / "rework").glob("failed_*/evidence.json"))
    assert any("runtime_regression" in path.read_text(encoding="utf-8") for path in retained)


@pytest.mark.asyncio
async def test_frozen_audio_metrics_use_whole_wav_and_only_block_explicit_rules(tmp_path: Path) -> None:
    import hashlib
    import struct
    import wave

    from app.services.l3_engine import QAReviewOutput, update_manifest_entry
    from test_l3_pipeline import FakeLLMResult

    calls = 0

    async def handler(slot: str, **kwargs: Any) -> Any:
        assert slot == "independent_qa"
        nonlocal calls
        calls += 1
        return FakeLLMResult(QAReviewOutput(passed=False, summary="音色主观不确定"), model_id="qa", family="review")

    _, projects, _, _, scheduler, l3, pid = _build_env(tmp_path, execution_mode="real", llm_handler=handler)
    _, _, l2, _ = projects.load_all(pid)
    pilot = next(node for node in l2.nodes if node.is_pilot_slice)
    pilot.slice_contract = _make_frozen_slice_contract(acceptance_clauses=[
        {"id": "ac_audio_peak", "discipline": "audio", "text": "sfx_bell PCM16 峰值 <= sfx_chime；sfx_bell 时长 >= 6 秒"},
        {"id": "ac_audio_listening", "discipline": "audio", "text": "风险音效应逐级增强，声部清晰可辨。"},
    ])
    projects.save_l2(pid, l2)
    pkg = scheduler.build_wave_task_package(pid, pilot.node_id)
    work = tmp_path / "audio-candidate"
    work.mkdir()

    def write_sound(asset_id: str, peak: int) -> Path:
        path = work / f"{asset_id}.wav"
        with wave.open(str(path), "wb") as track:
            track.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            # Only the last sample violates the limit, beyond the old five-second window.
            track.writeframes(b"\0\0" * 47999 + struct.pack("<h", peak))
        update_manifest_entry(work / "asset_manifest.json", asset_id, path.name, "wav", asset_id)
        return path

    bell = write_sound("sfx_bell", 16000)
    write_sound("sfx_chime", 8000)
    review_args = dict(
        project_id=pid, execution_mode="real", sandbox_dir=work, pkg=pkg,
        changed_files=[bell.name], producer_families=["producer"],
    )
    failed = await l3._run_single_independent_qa(**review_args)
    assert not failed.passed and calls == 0
    assert [item["requirement_id"] for item in failed.defect_items] == ["ac_audio_peak"]
    assert "16000" in failed.defects[0] and "8000" in failed.defects[0]
    assert hashlib.sha256(bell.read_bytes()).hexdigest() in failed.defects[0]

    write_sound("sfx_bell", 6000)
    verified = await l3._run_single_independent_qa(**review_args)
    assert verified.passed and calls == 1
    assert not verified.defects and not verified.review_blocked
    assert any("人工试听" in warning for warning in verified.warnings)
    assert "ac_audio_peak" in verified.summary and "SHA-256" in verified.summary


@pytest.mark.asyncio
async def test_independent_review_retry_uses_identical_retained_candidate_by_model_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.l3_engine import GeneratedCodeOutput, QAReviewOutput, _MergeRejected
    from test_l3_pipeline import FakeLLMResult

    calls = 0
    independent_available = False
    code = "window.GAME = { started: true };\n"
    rel = "src/modules/core_game.js"

    async def handler(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            nonlocal calls
            calls += 1
            return FakeLLMResult(GeneratedCodeOutput(file_path=rel, code=code), model_id="producer", family="producer")
        # Both reviewer IDs are in the same family as the producer. The first
        # retry is rejected because it is literally the same model ID; the
        # second uses a distinct model ID and is accepted without family purity.
        assert "producer" in (kwargs.get("avoid_model_ids") or [])
        return FakeLLMResult(
            QAReviewOutput(passed=True, summary="实物审校完成"),
            model_id="reviewer" if independent_available else "producer",
            family="producer",
        )

    settings, projects, _, _, _, l3, pid = _build_env(tmp_path, execution_mode="real", llm_handler=handler)
    _, _, l2, _ = projects.load_all(pid)
    pilot = next(node for node in l2.nodes if node.is_pilot_slice)
    pilot.tasks = [task for task in pilot.tasks if task.discipline == "system"]
    pilot.slice_contract = _make_frozen_slice_contract()
    projects.save_l2(pid, l2)

    failed = (await l3.rerun_group(pid, pilot.node_id, L3RerunGroupRequest())).receipts[-1]
    assert failed.technical_block == "acceptance_review_required"
    assert not failed.circuit_breaker_tripped
    saved = settings.history_dir / pid / "rework" / failed.failed_candidate_id / "files" / rel
    assert saved.read_text(encoding="utf-8") == code
    independent_available = True
    original_commit = l3._commit_merge_transaction

    async def reject_commit(**kwargs: Any) -> Any:
        raise _MergeRejected("L3_TEST_REJECTION", "预提交校验拒绝")

    monkeypatch.setattr(l3, "_commit_merge_transaction", reject_commit)
    rejected = (await l3.rerun_group(pid, pilot.node_id, L3RerunGroupRequest())).receipts[-1]
    assert rejected.technical_block == "merge_rejected"
    assert not rejected.circuit_breaker_tripped
    rejected_file = settings.history_dir / pid / "rework" / rejected.failed_candidate_id / "files" / rel
    assert rejected_file.read_bytes() == saved.read_bytes()
    monkeypatch.setattr(l3, "_commit_merge_transaction", original_commit)
    verified = await l3.rerun_group(pid, pilot.node_id, L3RerunGroupRequest())
    assert verified.receipts[-1].merged
    assert calls == 1
    assert (Path(verified.workspace_dir) / rel).read_bytes() == saved.read_bytes()


@pytest.mark.asyncio
async def test_twk04_hum04_con07_mock_core_uses_registered_audio_ids_from_frozen_contract(
    tmp_path: Path,
) -> None:
    """[TWK-04][HUM-04][CON-07] mock 程序也必须引用冻结契约里已登记的音频 ID，
    不能硬编码 sfx_* 而被未登记音频 ID 硬门判死；真实 L1 包使用 wav_action_hit /
    wav_combo_up 时 mock 三轮产出与合流仍然通过。
    """
    settings, projects, plugin, llm, l2_engine, l3, pid = _build_env(tmp_path)
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    # 与真实 L2 冻结一致：audio 任务的 asset_ids 即契约登记的真实 WAV ID。
    pilot.tasks[1].asset_ids = ["wav_action_hit", "wav_combo_up"]
    pilot.slice_contract = _make_frozen_slice_contract(
        audio_assets=[
            {
                "asset_id": "wav_action_hit",
                "path": "assets/audio/wav_action_hit.wav",
                "kind": "sfx",
                "label": "主动命中",
            },
            {
                "asset_id": "wav_combo_up",
                "path": "assets/audio/wav_combo_up.wav",
                "kind": "sfx",
                "label": "连击提升",
            },
        ],
        file_assets=[
            {
                "asset_id": "core_game",
                "path": "src/modules/core_game.js",
                "kind": "js",
                "label": "核心程序",
            }
        ],
    )
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    assert state.tasks["task_pilot_sys"].status == "merged"
    assert state.tasks["task_pilot_audio"].status == "merged"
    ws = settings.workspaces_dir / pid
    core = (ws / "src" / "modules" / "core_game.js").read_text(encoding="utf-8")
    assert "wav_action_hit" in core and "wav_combo_up" in core
    assert "sfx_click" not in core and "sfx_collect" not in core and "sfx_defeat" not in core
    assert (ws / "assets" / "audio" / "wav_action_hit.wav").is_file()
    assert (ws / "assets" / "audio" / "wav_combo_up.wav").is_file()
    kinds = [e.kind for e in projects.list_events(pid, limit=200).items]
    assert "l3_circuit_breaker" not in kinds

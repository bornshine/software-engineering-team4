"""API-layer tests for the governance/L3 runtime routes (CON-01/02/03/06/07/08).

These tests exercise the HTTP boundary: response models, Chinese ErrorEnvelope
errors, read-only impact preview, job records, idempotent retries and stale
revision rejection.  Engine-internal L3 behaviour is covered by the L3 test
suite; the L3 engine methods are stubbed here so the API layer is verified on
its own (and the suite stays green while the parallel l3-rules work lands).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.governance import TaskCandidateResponse
from app.models.l3 import CandidateCheckResponse

ERROR_KEYS = {"code", "title", "meaning", "action", "layer", "retryable", "details"}
JOB_FIELDS = {
    "job_id",
    "project_id",
    "layer",
    "operation",
    "actor",
    "target",
    "status",
    "current_step",
    "started_at",
    "updated_at",
    "finished_at",
    "result_summary",
    "error",
}


def _create_project(client, name: str = "治理接口测试项目") -> str:
    r = client.post(
        "/api/v1/projects",
        json={
            "project_name": name,
            "idea_text": "一个关于时间循环的小体量解谜游戏，玩家通过回溯线索破解钟楼机关。",
            "execution_mode": "mock",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["project_id"]
    return body["project_id"]


def _assert_chinese_envelope(resp, status: int, code: str) -> dict[str, Any]:
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body.keys()) == ERROR_KEYS
    assert body["code"] == code
    assert body["title"] and body["meaning"]
    assert any("\u4e00" <= ch <= "\u9fff" for ch in body["meaning"])
    assert body["retryable"] is False
    return body


# ---------------------------------------------------------------------------
# 契约路由 / 错误路径 (CON-01 / CON-08)
# ---------------------------------------------------------------------------


def test_governance_routes_unknown_project_return_unified_chinese_envelope(client):
    """CON-01/CON-08: 新治理路由项目不存在时统一 404 ErrorEnvelope（中文可解释）。"""
    missing = "prj_missing_governance"
    for method, path, payload in (
        ("get", f"/api/v1/projects/{missing}/governance/decisions", None),
        ("get", f"/api/v1/projects/{missing}/governance/jobs", None),
        ("post", f"/api/v1/projects/{missing}/governance/impact", {"action": "rerun_group", "group_id": "g1"}),
    ):
        resp = getattr(client, method)(path, **({"json": payload} if payload is not None else {}))
        body = _assert_chinese_envelope(resp, 404, "PROJECT_NOT_FOUND")
        assert body["details"]["project_id"] == missing


def test_new_l3_routes_unknown_project_return_unified_envelope(client):
    """CON-07/CON-08: 三条新增 L3 路由对未知项目返回统一 404 ErrorEnvelope。"""
    missing = "prj_missing_l3"
    r = client.get(f"/api/v1/projects/{missing}/l3/tasks/t_demo/candidate")
    body = _assert_chinese_envelope(r, 404, "PROJECT_NOT_FOUND")
    assert body["details"]["project_id"] == missing
    r = client.post(f"/api/v1/projects/{missing}/l3/tasks/t_demo/candidate/check", json={})
    _assert_chinese_envelope(r, 404, "PROJECT_NOT_FOUND")
    r = client.post(f"/api/v1/projects/{missing}/l3/recovery", json={"action": "reverify"})
    _assert_chinese_envelope(r, 404, "PROJECT_NOT_FOUND")


# ---------------------------------------------------------------------------
# GET /governance/jobs — 作业记录 (CON-02 / CON-04)
# ---------------------------------------------------------------------------


def test_jobs_route_lists_persisted_jobs_in_order_with_full_fields(client):
    """CON-02: 作业记录持久化、字段完整、按开始时间有序，完成/运行状态如实返回。"""
    pid = _create_project(client)
    c = client.app.state.container
    first = c.projects.start_job(
        pid, layer="l2", operation="generate_plan", actor="排程测试", target="切片 plan_v1", current_step="planning"
    )
    assert first.status == "running"
    c.projects.update_job(first.job_id, current_step="scoring", result_summary="进行中")
    c.projects.finish_job(first.job_id, status="completed", result_summary="排程完成", current_step="done")
    with c.locks.exclusive_sync_admin(project_id=pid, operation="gate_release", actor="人类导演") as active:
        second = c.projects.start_job(
            pid, layer="api", operation="gate_release", actor="人类导演", target="门禁 4", current_step="releasing"
        )
        assert second.job_id == active.job_id

        r = client.get(f"/api/v1/projects/{pid}/governance/jobs")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["project_id"] == pid
        items = body["items"]
        assert [it["job_id"] for it in items] == [first.job_id, second.job_id]
        for it in items:
            assert set(it.keys()) == JOB_FIELDS
            assert it["project_id"] == pid
            assert it["layer"] in {"l1", "l2", "l3", "api"}
            assert it["status"] in {"running", "completed", "failed", "interrupted", "recovering"}
        assert items[0]["status"] == "completed"
        assert items[0]["operation"] == "generate_plan"
        assert items[0]["actor"] == "排程测试"
        assert items[0]["result_summary"] == "排程完成"
        assert items[0]["finished_at"]
        assert items[1]["status"] == "running"
        assert items[1]["layer"] == "api"
        assert items[1]["target"] == "门禁 4"
        assert items[1]["finished_at"] == ""

        # 项目总览中也应看到正在运行的作业
        overview = client.get(f"/api/v1/projects/{pid}").json()
        assert overview["is_running"] is True
        assert overview["active_job"]["job_id"] == second.job_id
        assert overview["active_job"]["operation"] == "gate_release"

    # 作业结束后列表如实收尾为终态
    items = client.get(f"/api/v1/projects/{pid}/governance/jobs").json()["items"]
    assert [it["job_id"] for it in items] == [first.job_id, second.job_id]
    assert items[1]["status"] == "completed"
    assert items[1]["finished_at"] != ""


def test_start_job_adopts_active_lock_job_and_is_idempotent(client):
    """CON-02/CON-04/CON-03: 锁内登记复用同一作业；同一 client_request_id 重试不新增作业。"""
    pid = _create_project(client)
    c = client.app.state.container
    with c.locks.exclusive_sync_admin(project_id=pid, operation="gate_release", actor="人类导演") as active:
        adopted = c.projects.start_job(
            pid,
            layer="api",
            operation="gate_release",
            actor="人类导演",
            target="门禁 4",
            current_step="releasing",
            client_request_id="req-gate-1",
        )
        assert adopted.job_id == active.job_id
        replay = c.projects.start_job(
            pid,
            layer="api",
            operation="gate_release",
            actor="人类导演",
            target="门禁 4",
            client_request_id="req-gate-1",
        )
        assert replay.job_id == active.job_id
        rows = [j for j in c.db.list_jobs(pid) if j["status"] == "running"]
        assert len(rows) == 1
        assert rows[0]["job_id"] == active.job_id
        assert rows[0]["target"] == "门禁 4"
        assert rows[0]["operation"] == "gate_release"
        r = client.get(f"/api/v1/projects/{pid}/governance/jobs")
        running = [it for it in r.json()["items"] if it["status"] == "running"]
        assert [it["job_id"] for it in running] == [active.job_id]
        overview = client.get(f"/api/v1/projects/{pid}").json()
        assert overview["active_job"]["job_id"] == active.job_id

    # 锁释放后作业收尾为终态，概览不再显示活跃作业
    overview = client.get(f"/api/v1/projects/{pid}").json()
    assert overview["active_job"] is None
    assert overview["is_running"] is False
    items = client.get(f"/api/v1/projects/{pid}/governance/jobs").json()["items"]
    assert len([it for it in items if it["job_id"] == active.job_id]) == 1
    assert items[0]["status"] == "completed"
    assert items[0]["finished_at"]


def test_start_job_replay_by_client_request_id_returns_existing_job(client):
    """CON-03/CON-06: 同一 client_request_id 的重复 start_job 只持久化一个作业并返回原记录。"""
    pid = _create_project(client)
    c = client.app.state.container
    a = c.projects.start_job(pid, layer="l3", operation="run_waves", actor="人类导演", client_request_id="req-wave-1")
    b = c.projects.start_job(pid, layer="l3", operation="run_waves", actor="人类导演", client_request_id="req-wave-1")
    assert a.job_id == b.job_id
    rows = [j for j in c.db.list_jobs(pid) if j.get("client_request_id") == "req-wave-1"]
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# GET /governance/decisions — 人工决定账本 (CON-03 / CON-06)
# ---------------------------------------------------------------------------


def test_decisions_route_empty_then_persisted_with_idempotent_retry(client):
    """CON-03/CON-06: 人工决定真实持久化；相同 client_request_id 重试返回原决定，不同内容冲突报错。"""
    pid = _create_project(client)
    c = client.app.state.container
    r = client.get(f"/api/v1/projects/{pid}/governance/decisions")
    assert r.status_code == 200
    assert r.json() == {"project_id": pid, "items": []}

    kwargs = dict(
        project_id=pid,
        gate="plan_approval",
        action="approve",
        target_kind="project",
        target_id="plan_v1",
        object_version="1",
        object_fingerprint="fp_plan_1",
        note="批准排期",
        actor="人类导演",
        client_request_id="req-decision-1",
    )
    decision = c.projects.record_decision(**kwargs)
    replay = c.projects.record_decision(**kwargs)
    assert replay.decision_id == decision.decision_id

    r = client.get(f"/api/v1/projects/{pid}/governance/decisions")
    assert r.status_code == 200
    body = r.json()
    assert body["project_id"] == pid
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["decision_id"] == decision.decision_id
    assert item["client_request_id"] == "req-decision-1"
    assert item["gate"] == "plan_approval"
    assert item["target_id"] == "plan_v1"
    assert item["invalidated"] is False
    for key in ("decision_id", "project_id", "gate", "action", "target_kind", "target_id", "actor", "created_at"):
        assert key in item

    # 相同幂等编号但不同决定内容 → 拒绝且不新增记录
    with pytest.raises(Exception) as ei:
        c.projects.record_decision(**{**kwargs, "target_id": "plan_v2", "action": "reject"})
    assert getattr(getattr(ei.value, "envelope", None), "code", "") == "IDEMPOTENCY_CONFLICT"
    assert len(client.get(f"/api/v1/projects/{pid}/governance/decisions").json()["items"]) == 1


# ---------------------------------------------------------------------------
# POST /governance/impact — 只读影响预览 (ST-07 / CON-08)
# ---------------------------------------------------------------------------


def _snapshot_state(c, pid: str) -> dict[str, Any]:
    row = c.db.get_project_row(pid)
    assert row is not None
    events = c.db.list_events(pid)
    decisions = c.db.list_human_decisions(pid)
    return {
        "l1": row["l1_state_json"],
        "l2": row["l2_state_json"],
        "l3": row["l3_state_json"],
        "l2_revision": row["l2_revision"],
        "l3_revision": row["l3_revision"],
        "status": row["status"],
        "updated_at": row["updated_at"],
        "events": len(events),
        "decisions": len(decisions),
    }


def test_impact_preview_returns_shape_and_never_mutates_state(client):
    """ST-07/CON-08: 影响预览返回真实结构且严格只读，不改变状态、版本、事件或人工决定。"""
    pid = _create_project(client)
    c = client.app.state.container
    before = _snapshot_state(c, pid)

    r = client.post(
        f"/api/v1/projects/{pid}/governance/impact",
        json={"action": "rerun_group", "group_id": "grp_unknown", "rework_group_ids": []},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body.keys()) == {
        "project_id",
        "action",
        "affected_node_ids",
        "preserved_node_ids",
        "affected_task_ids",
        "invalidated_decisions",
        "invalidated_reports",
        "release_will_invalidate",
        "requires_reconfirm",
        "message",
    }
    assert body["project_id"] == pid
    assert body["action"] == "rerun_group"
    assert isinstance(body["affected_node_ids"], list)
    assert isinstance(body["preserved_node_ids"], list)
    assert isinstance(body["affected_task_ids"], list)
    assert isinstance(body["invalidated_decisions"], list)
    assert isinstance(body["invalidated_reports"], list)
    assert isinstance(body["release_will_invalidate"], bool)
    assert isinstance(body["requires_reconfirm"], bool)

    after = _snapshot_state(c, pid)
    assert after == before, "impact 预览必须是只读的，不得修改任何持久化状态"

    # 无效 action 由契约校验统一拦截
    r = client.post(f"/api/v1/projects/{pid}/governance/impact", json={"action": "drop_database"})
    body = _assert_chinese_envelope(r, 422, "VALIDATION_ERROR")
    assert body["details"]["errors"]
    assert _snapshot_state(c, pid) == before


# ---------------------------------------------------------------------------
# 新增 L3 路由：candidate / candidate check / recovery（委托引擎，签名冻结）
# ---------------------------------------------------------------------------


def test_l3_candidate_routes_delegate_and_unknown_task_404(client, monkeypatch):
    """HUM-02/CON-07: 候选读取与预览检查委托引擎；未知任务返回中文 TASK_NOT_FOUND。"""
    pid = _create_project(client)
    c = client.app.state.container
    eng = c.l3_engine
    calls: dict[str, Any] = {}

    monkeypatch.setattr(eng, "get_state", lambda project_id: SimpleNamespace(tasks={"t_demo": object()}), raising=True)

    def fake_candidate(project_id: str, task_id: str) -> TaskCandidateResponse:
        calls["candidate"] = (project_id, task_id)
        return TaskCandidateResponse(
            project_id=project_id,
            task_id=task_id,
            group_id="grp_core",
            candidate_id="cand_1",
            candidate_version=2,
            candidate_fingerprint="fp_cand_1",
            candidate_files=["index.html"],
            auto_qa_passed=True,
            preview_index_html="<html></html>",
        )

    def fake_check(project_id: str, task_id: str, req) -> CandidateCheckResponse:
        calls["check"] = (project_id, task_id, req.viewport_width, req.viewport_height)
        return CandidateCheckResponse(
            project_id=project_id,
            task_id=task_id,
            candidate_id="cand_1",
            candidate_version=2,
            passed=True,
            preview_index_html="<html></html>",
        )

    monkeypatch.setattr(eng, "get_task_candidate", fake_candidate, raising=False)
    monkeypatch.setattr(eng, "check_task_candidate", fake_check, raising=False)

    r = client.get(f"/api/v1/projects/{pid}/l3/tasks/t_demo/candidate")
    assert r.status_code == 200, r.text
    body = r.json()
    assert calls["candidate"] == (pid, "t_demo")
    assert body["project_id"] == pid and body["task_id"] == "t_demo"
    assert body["group_id"] == "grp_core"
    assert body["candidate_id"] == "cand_1" and body["candidate_version"] == 2
    assert body["candidate_files"] == ["index.html"]
    assert body["auto_qa_passed"] is True
    assert body["preview_index_html"] == "<html></html>"
    assert body["mock"] is False

    r = client.post(
        f"/api/v1/projects/{pid}/l3/tasks/t_demo/candidate/check",
        json={"viewport_width": 1280, "viewport_height": 720},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert calls["check"] == (pid, "t_demo", 1280, 720)
    assert body["passed"] is True
    assert body["candidate_id"] == "cand_1"

    # 未知任务：不调用引擎的候选方法，直接 404 TASK_NOT_FOUND（中文 ErrorEnvelope）
    body = _assert_chinese_envelope(
        client.get(f"/api/v1/projects/{pid}/l3/tasks/t_missing/candidate"), 404, "TASK_NOT_FOUND"
    )
    assert body["details"]["task_id"] == "t_missing"
    _assert_chinese_envelope(
        client.post(f"/api/v1/projects/{pid}/l3/tasks/t_missing/candidate/check", json={}), 404, "TASK_NOT_FOUND"
    )
    assert calls["candidate"] == (pid, "t_demo")

    # 预览检查请求体校验
    _assert_chinese_envelope(
        client.post(
            f"/api/v1/projects/{pid}/l3/tasks/t_demo/candidate/check",
            json={"viewport_width": "not-an-int"},
        ),
        422,
        "VALIDATION_ERROR",
    )


def test_l3_candidate_routes_await_async_engine_methods(client, monkeypatch):
    """HUM-02: 引擎方法为 async 时路由正确等待结果。"""
    pid = _create_project(client)
    eng = client.app.state.container.l3_engine
    monkeypatch.setattr(eng, "get_state", lambda project_id: SimpleNamespace(tasks={"t_async": object()}), raising=True)

    async def fake_candidate(project_id: str, task_id: str) -> TaskCandidateResponse:
        return TaskCandidateResponse(project_id=project_id, task_id=task_id, group_id="g", candidate_id="c_async")

    async def fake_check(project_id: str, task_id: str, req) -> CandidateCheckResponse:
        return CandidateCheckResponse(project_id=project_id, task_id=task_id, candidate_id="c_async", passed=False, issues=["缺入口"])

    monkeypatch.setattr(eng, "get_task_candidate", fake_candidate, raising=False)
    monkeypatch.setattr(eng, "check_task_candidate", fake_check, raising=False)

    r = client.get(f"/api/v1/projects/{pid}/l3/tasks/t_async/candidate")
    assert r.status_code == 200 and r.json()["candidate_id"] == "c_async"
    r = client.post(f"/api/v1/projects/{pid}/l3/tasks/t_async/candidate/check", json={})
    assert r.status_code == 200
    assert r.json()["passed"] is False and r.json()["issues"] == ["缺入口"]


def test_l3_recovery_route_delegates_request_and_validates_action(client, monkeypatch):
    """CON-07: 恢复路由把动作与备注原样委托给 L3Engine.apply_recovery_action，非法动作 422。"""
    pid = _create_project(client)
    c = client.app.state.container
    eng = c.l3_engine
    state = eng.get_state(pid)
    captured: dict[str, Any] = {}

    async def fake_recovery(project_id: str, req):
        captured["project_id"] = project_id
        captured["action"] = req.action
        captured["note"] = req.note
        return state.model_copy(update={"revision": state.revision + 1})

    monkeypatch.setattr(eng, "apply_recovery_action", fake_recovery, raising=False)

    r = client.post(f"/api/v1/projects/{pid}/l3/recovery", json={"action": "reverify", "note": "重新验收"})
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == state.revision + 1
    assert captured == {"project_id": pid, "action": "reverify", "note": "重新验收"}

    body = _assert_chinese_envelope(
        client.post(f"/api/v1/projects/{pid}/l3/recovery", json={"action": "auto_continue"}), 422, "VALIDATION_ERROR"
    )
    assert body["details"]["errors"]


def test_l3_recovery_route_supports_sync_engine_method(client, monkeypatch):
    """CON-07: 引擎方法为同步实现时路由同样正确返回。"""
    pid = _create_project(client)
    eng = client.app.state.container.l3_engine
    state = eng.get_state(pid)
    seen = {}

    def fake_recovery(project_id: str, req):
        seen["action"] = req.action
        return state

    monkeypatch.setattr(eng, "apply_recovery_action", fake_recovery, raising=False)
    r = client.post(f"/api/v1/projects/{pid}/l3/recovery", json={"action": "rerun"})
    assert r.status_code == 200, r.text
    assert seen["action"] == "rerun"
    assert r.json()["revision"] == state.revision


# ---------------------------------------------------------------------------
# L3 人工变更的运行时守卫：expected_revision / client_request_id (CON-03 / CON-06)
# ---------------------------------------------------------------------------


def _l3_mutations(pid: str, client_request_id: str, expected_revision: int):
    """(scope label, method, path, method_name, body, altered body) for the 5 L3 mutations."""
    base = {"client_request_id": client_request_id, "expected_revision": expected_revision}
    return [
        (
            "waves",
            "post",
            f"/api/v1/projects/{pid}/l3/waves/run",
            "run_waves",
            {**base, "run_until_pause": False},
            {**base, "run_until_pause": True},
        ),
        (
            "rerun",
            "post",
            f"/api/v1/projects/{pid}/l3/groups/grp_core/rerun",
            "rerun_group",
            {**base, "feedback": "修复按钮", "target_disciplines": ["programmer"]},
            {**base, "feedback": "另一个反馈", "target_disciplines": ["programmer"]},
        ),
        (
            "review",
            "post",
            f"/api/v1/projects/{pid}/l3/tasks/t_demo/review",
            "review_task",
            {**base, "approved": True, "note": "通过"},
            {**base, "approved": False, "note": "通过"},
        ),
        (
            "rollback",
            "post",
            f"/api/v1/projects/{pid}/l3/tasks/t_demo/rollback",
            "rollback_task",
            {**base, "version": 1, "note": "回滚"},
            {**base, "version": 2, "note": "回滚"},
        ),
        (
            "gate_release",
            "post",
            f"/api/v1/projects/{pid}/l3/gate/release",
            "gate_release",
            {**base, "approved": True, "rework_group_ids": [], "note": "封版"},
            {**base, "approved": False, "rework_group_ids": [], "note": "封版"},
        ),
    ]


def _mock_l3_mutations(monkeypatch, eng, state) -> list[tuple]:
    calls: list[tuple] = []

    def make_fake(name: str):
        async def fake(*args, **kwargs):
            calls.append((name, args))
            return state

        return fake

    for name in ("run_waves", "rerun_group", "review_task", "rollback_task", "gate_release"):
        monkeypatch.setattr(eng, name, make_fake(name), raising=True)
    return calls


@pytest.mark.parametrize("index", [0, 1, 2, 3, 4])
def test_l3_mutations_reject_stale_expected_revision_without_calling_engine(client, monkeypatch, index):
    """CON-03: expected_revision 过期时返回 409 STATE_CONFLICT，不调用引擎、不写任何状态。"""
    pid = _create_project(client)
    c = client.app.state.container
    eng = c.l3_engine
    state = eng.get_state(pid)
    calls = _mock_l3_mutations(monkeypatch, eng, state)
    label, method, path, _name, body, _altered = _l3_mutations(pid, "req-stale", state.revision + 7)[index]
    before = _snapshot_state(c, pid)

    r = getattr(client, method)(path, json=body)
    err = _assert_chinese_envelope(r, 409, "STATE_CONFLICT")
    assert err["details"]["expected"] == state.revision + 7
    assert err["details"]["actual"] == state.revision
    assert calls == [], f"{label} 在版本冲突时不得触达引擎"
    after = _snapshot_state(c, pid)
    assert after["l3"] == before["l3"] and after["l3_revision"] == before["l3_revision"]
    assert after["decisions"] == before["decisions"]


@pytest.mark.parametrize("index", [0, 1, 2, 3, 4])
def test_l3_mutations_idempotent_retry_and_conflicting_reuse(client, monkeypatch, index):
    """CON-03/CON-06: 同一 client_request_id + 同一请求重试返回原结果不再执行；同号不同内容被拒。"""
    pid = _create_project(client)
    c = client.app.state.container
    eng = c.l3_engine
    state = eng.get_state(pid)
    calls = _mock_l3_mutations(monkeypatch, eng, state)
    label, method, path, _name, body, altered = _l3_mutations(pid, "req-idem", state.revision)[index]

    r1 = getattr(client, method)(path, json=body)
    assert r1.status_code == 200, f"{label}: {r1.text}"
    assert len(calls) == 1
    assert r1.json()["revision"] == state.revision

    # 网络重试：即便此刻 expected_revision 已不再等于旧值（模拟真实推进后），仍返回原答复
    r2 = getattr(client, method)(path, json=body)
    assert r2.status_code == 200, f"{label} 重试: {r2.text}"
    assert r2.json() == r1.json()
    assert len(calls) == 1, f"{label} 重试不得再次执行引擎"

    # 同号不同内容 → 409 IDEMPOTENCY_CONFLICT，不执行引擎、不覆盖原答复
    r3 = getattr(client, method)(path, json=altered)
    err = _assert_chinese_envelope(r3, 409, "IDEMPOTENCY_CONFLICT")
    assert err["details"]["client_request_id"] == "req-idem"
    assert len(calls) == 1

    # 不带幂等编号的请求仍会调用引擎
    plain = {k: v for k, v in body.items() if k != "client_request_id"}
    r4 = getattr(client, method)(path, json=plain)
    assert r4.status_code == 200, f"{label}: {r4.text}"
    assert len(calls) == 2


def test_l3_review_route_unknown_project_404_and_unknown_body_422(client):
    """CON-01/CON-08: review 路由未知项目 404、缺少必填字段 422，均统一 ErrorEnvelope。"""
    r = client.post("/api/v1/projects/prj_missing_review/l3/tasks/t1/review", json={"approved": True})
    body = _assert_chinese_envelope(r, 404, "PROJECT_NOT_FOUND")
    assert body["details"]["project_id"] == "prj_missing_review"

    pid = _create_project(client)
    r = client.post(f"/api/v1/projects/{pid}/l3/tasks/t1/review", json={"note": "没有 approved"})
    _assert_chinese_envelope(r, 422, "VALIDATION_ERROR")


def test_concurrent_l3_retries_with_same_key_only_execute_once(client, monkeypatch):
    """CON-03/CON-06: 同号并发重试时最多产生一次引擎执行，且多个成功答复内容一致。"""
    pid = _create_project(client)
    c = client.app.state.container
    eng = c.l3_engine
    state = eng.get_state(pid)
    calls: list[str] = []

    async def fake_review(project_id: str, task_id: str, req):
        calls.append(req.client_request_id)
        return state

    monkeypatch.setattr(eng, "review_task", fake_review, raising=True)
    body = {"approved": True, "client_request_id": "req-concurrent", "expected_revision": state.revision}

    async def run_both():
        from httpx import ASGITransport, AsyncClient

        transport = ASGITransport(app=client.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await asyncio.gather(
                ac.post(f"/api/v1/projects/{pid}/l3/tasks/t_demo/review", json=body),
                ac.post(f"/api/v1/projects/{pid}/l3/tasks/t_demo/review", json=body),
            )

    responses = asyncio.run(run_both())
    statuses = sorted(r.status_code for r in responses)
    # 要么两次都成功（第二次命中幂等缓存），要么一次成功一次被作业互斥/版本冲突拒绝
    assert statuses[0] == 200, [r.text for r in responses]
    assert all(s in (200, 409) for s in statuses)
    # 引擎层 fake 无互斥锁，但路由守卫保证同一编号只执行一次（两次都成功时）
    assert statuses == [200, 200]
    first, second = responses
    assert first.json() == second.json()
    assert len(calls) == 1

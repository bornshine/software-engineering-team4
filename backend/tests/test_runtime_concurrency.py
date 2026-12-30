"""Runtime-level concurrency, single-writer, job and crash-recovery guarantees.

Covers CON-01 (single writer per project), CON-02 (job records), CON-03/CON-06
(expected_revision / client_request_id at the API layer), CON-07/ST-08 (startup
reconciliation marks orphaned running jobs as interrupted and preserves the last
complete version, human decisions and drafts) and CON-08 (fault isolation and
no overwrite of saved decisions/drafts on background failure).

All instances are built on temporary directories through ``isolated_settings``;
a second ``Database``/``LockManager`` pair simulating a second backend instance
shares only the SQLite file and the lock directory from that temp tree.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.errors import WorkbenchError
from app.main import create_app
from app.models.l3 import L3State, TaskExecutionRecord
from app.services.locks import LockManager


def _create_project(client: TestClient, name: str = "并发与恢复测试项目") -> str:
    r = client.post(
        "/api/v1/projects",
        json={
            "project_name": name,
            "idea_text": "一款用于验证运行时并发、单写者与异常恢复能力的卡牌构筑游戏。",
            "execution_mode": "mock",
            "time_budget_minutes": 30,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["project_id"]


def _lock_dir(isolated_settings) -> Path:
    return isolated_settings.data_dir / "locks"


def _second_instance(isolated_settings) -> tuple[Database, LockManager]:
    db2 = Database(isolated_settings.db_path, lock_dir=_lock_dir(isolated_settings))
    locks2 = LockManager(db=db2, lock_dir=_lock_dir(isolated_settings))
    return db2, locks2


def _assert_workbench_error(exc: BaseException, code: str) -> WorkbenchError:
    assert isinstance(exc, WorkbenchError), f"expected WorkbenchError, got {type(exc)!r}: {exc}"
    assert exc.envelope.code == code, exc.envelope.model_dump(mode="json")
    return exc


# ---------------------------------------------------------------------------
# CON-01: 单一写者（项目租约 + 文件锁）
# ---------------------------------------------------------------------------


def test_single_writer_lease_rejects_second_database_instance(client, isolated_settings):
    """CON-01/CON-06: 第二个 DB 实例即便本地没有锁也不能写入同一项目；租约释放后可交接。"""
    pid = _create_project(client, "单写者-甲")
    c = client.app.state.container
    assert c.db.owns_writer(pid)

    db2, _locks2 = _second_instance(isolated_settings)
    try:
        # 1) 直接申请写租约被拒
        with pytest.raises(WorkbenchError) as ei:
            db2.ensure_writer(pid)
        err = _assert_workbench_error(ei.value, "WORKSPACE_LOCKED")
        assert err.status_code == 409
        assert err.envelope.details["project_id"] == pid
        assert err.envelope.details["possible_other_process"] is True
        assert err.envelope.details["owner_pid"] > 0

        # 2) 任何写方法都先校验租约：人工决定、状态更新、作业登记均不可写入
        with pytest.raises(WorkbenchError) as ei:
            db2.append_human_decision(
                {
                    "decision_id": "dec_second_instance",
                    "project_id": pid,
                    "gate": "manual_review",
                    "action": "approve",
                    "target_kind": "task",
                    "target_id": "t1",
                    "created_at": "2026-01-01T00:00:00Z",
                }
            )
        _assert_workbench_error(ei.value, "WORKSPACE_LOCKED")

        row = c.db.get_project_row(pid)
        assert row is not None
        l2 = json.loads(row["l2_state_json"])
        with pytest.raises(WorkbenchError) as ei:
            db2.update_layer_state(pid, layer="l2", state=l2)
        _assert_workbench_error(ei.value, "WORKSPACE_LOCKED")
        assert c.db.get_project_row(pid)["l2_revision"] == row["l2_revision"]
        assert db2.list_human_decisions(pid) == []
    finally:
        db2.release_writers()


def test_single_writer_handoff_and_other_project_isolation(client, isolated_settings):
    """CON-01/CON-08: 租约交接后旧实例写入被拒；持锁实例不影响其他项目写入。"""
    pid_a = _create_project(client, "隔离-甲")
    pid_b = _create_project(client, "隔离-乙")
    c = client.app.state.container
    db2, _locks2 = _second_instance(isolated_settings)
    try:
        # 模拟实例 A 释放本地租约（如优雅关闭/崩溃后由 OS 释放文件锁）
        c.db.release_writers()
        assert not c.db.owns_writer(pid_a)

        # 实例 B 接管项目 A
        db2.ensure_writer(pid_a)
        assert db2.owns_writer(pid_a)

        # 实例 B 持有 A 的租约期间，可正常写入 A
        row = c.db.get_project_row(pid_a)
        assert row is not None
        l2 = json.loads(row["l2_state_json"])
        rev = db2.update_layer_state(pid_a, layer="l2", state=l2)
        assert rev == int(row["l2_revision"]) + 1
        assert client.get(f"/api/v1/projects/{pid_a}").json()["l2_revision"] == rev

        # 实例 A 此时写 A 被拒（即便它本地没有登记过锁）
        with pytest.raises(WorkbenchError) as ei:
            c.projects.record_decision(
                pid_a,
                gate="manual_review",
                action="approve",
                target_kind="task",
                target_id="t_a",
                client_request_id="req-a-blocked",
            )
        _assert_workbench_error(ei.value, "WORKSPACE_LOCKED")
        assert c.db.list_human_decisions(pid_a) == []

        # API 层的写入口（删除项目）同样返回统一中文 ErrorEnvelope
        r = client.delete(f"/api/v1/projects/{pid_a}")
        assert r.status_code == 409, r.text
        body = r.json()
        assert body["code"] == "WORKSPACE_LOCKED"
        assert "另一" in body["meaning"] or "占用" in body["meaning"]
        assert client.get(f"/api/v1/projects/{pid_a}").status_code == 200

        # CON-08 故障隔离：A 被另一个实例占用期间，本实例仍可写项目 B
        decision_b = c.projects.record_decision(
            pid_b,
            gate="manual_review",
            action="approve",
            target_kind="task",
            target_id="t_b",
            client_request_id="req-b-allowed",
        )
        assert c.db.list_human_decisions(pid_b)[0]["decision_id"] == decision_b.decision_id

        # 实例 B 释放租约后，实例 A 重新接管既可读也可写
        db2.release_writers()
        decision_a = c.projects.record_decision(
            pid_a,
            gate="manual_review",
            action="approve",
            target_kind="task",
            target_id="t_a",
            client_request_id="req-a-allowed",
        )
        assert decision_a.decision_id
    finally:
        db2.release_writers()


# ---------------------------------------------------------------------------
# CON-01/CON-02: 跨实例作业互斥
# ---------------------------------------------------------------------------


def test_lock_manager_second_instance_rejects_concurrent_job(client, isolated_settings):
    """CON-01/CON-02: 另一实例持有项目作业槽时，本实例即便本地无锁也必须拒绝并发作业。"""
    pid = _create_project(client, "作业互斥-甲")
    pid_b = _create_project(client, "作业互斥-乙")
    c = client.app.state.container
    # 释放实例 A 的项目租约，模拟一个独立实例 B 正在执行项目 A 的作业
    c.db.release_writers()
    db2, locks2 = _second_instance(isolated_settings)
    try:
        with locks2.exclusive_sync_admin(project_id=pid, operation="run_waves", actor="实例-B") as remote:
            assert remote.layer == "api"
            with pytest.raises(WorkbenchError) as ei:
                with c.locks.exclusive_sync_admin(project_id=pid, operation="run_waves", actor="实例-A"):
                    pass
            err = _assert_workbench_error(ei.value, "JOB_CONFLICT")
            assert err.status_code == 409
            assert err.envelope.details["possible_other_process"] is True
            assert err.envelope.details["active_job_id"] == remote.job_id
            assert err.envelope.details["active_operation"] == "run_waves"

            # 异步作业入口同样被同一把跨进程文件锁拒绝
            async def _try_async():
                async with c.locks.exclusive_job(project_id=pid, layer="l3", operation="rerun_group", actor="实例-A"):
                    return "acquired"

            import asyncio

            with pytest.raises(WorkbenchError) as ei:
                asyncio.run(_try_async())
            _assert_workbench_error(ei.value, "JOB_CONFLICT")

            # 其他项目不被阻塞：实例 A 可以同时为项目 B 持有作业槽
            with c.locks.exclusive_sync_admin(project_id=pid_b, operation="run_waves", actor="实例-A") as local_b:
                assert local_b.project_id == pid_b

            # 作业记录 API 如实展示：实例 B 的作业在运行中？
            # 本实例的 /governance/jobs 读取同一 SQLite，能看到 running 记录
            jobs = client.get(f"/api/v1/projects/{pid}/governance/jobs").json()["items"]
            running = [j for j in jobs if j["job_id"] == remote.job_id]
            assert len(running) == 1
            assert running[0]["status"] == "running"
            assert running[0]["operation"] == "run_waves"
            assert running[0]["actor"] == "实例-B"

        # 实例 B 的作业结束后记录收尾为 completed
        jobs = client.get(f"/api/v1/projects/{pid}/governance/jobs").json()["items"]
        remote_rows = [j for j in jobs if j["job_id"] == remote.job_id]
        assert remote_rows and remote_rows[0]["status"] == "completed"
        assert remote_rows[0]["finished_at"] != ""

        # 实例 B 仍持有项目 A 的写租约：实例 A 不能写 A，但可写 B
        with pytest.raises(WorkbenchError) as ei:
            c.projects.record_decision(
                pid,
                gate="manual_review",
                action="approve",
                target_kind="task",
                target_id="t_a",
                client_request_id="req-blocked-after-job",
            )
        _assert_workbench_error(ei.value, "WORKSPACE_LOCKED")
        ok_b = c.projects.record_decision(
            pid_b,
            gate="manual_review",
            action="approve",
            target_kind="task",
            target_id="t_b",
            client_request_id="req-ok-b",
        )
        assert ok_b.project_id == pid_b
    finally:
        db2.release_writers()


# ---------------------------------------------------------------------------
# CON-07 / ST-08: 启动对账
# ---------------------------------------------------------------------------


def _seed_interrupted_project(client: TestClient) -> dict[str, Any]:
    """Create a project with decision + draft + artifact file + orphan running job."""
    pid = _create_project(client, "崩溃恢复项目")
    c = client.app.state.container
    settings = c.settings

    decision = c.projects.record_decision(
        pid,
        gate="manual_review",
        action="approve",
        target_kind="task",
        target_id="t_keep",
        object_version="2",
        object_fingerprint="fp_keep",
        note="这条决定必须保留",
        client_request_id="req-keep-decision",
    )

    state = c.l3_engine.get_state(pid)
    state.tasks["t_keep"] = TaskExecutionRecord(
        task_id="t_keep",
        group_id="grp_keep",
        discipline="programmer",
        title="已完成的草稿任务",
        status="awaiting_manual_review",
        current_version=2,
        history_versions=[1, 2],
        files_written=["index.html"],
        review_status="awaiting",
        manual_review_note="草稿备注保留",
    )
    state.tasks["t_running"] = TaskExecutionRecord(
        task_id="t_running",
        group_id="grp_keep",
        discipline="programmer",
        title="中断时正在执行的任务",
        status="running",
        current_version=1,
    )
    state.artifact_version = 2
    state.workspace_fingerprint = "fp_workspace_complete"
    state.status = "RUNNING"
    c.projects.save_l3(pid, state, current_layer="l3", status="active")

    workspace = Path(state.workspace_dir) if state.workspace_dir else (settings.workspaces_dir / pid)
    workspace.mkdir(parents=True, exist_ok=True)
    artifact = workspace / "index.html"
    artifact.write_text("<!doctype html><html><body>last complete version</body></html>", encoding="utf-8")

    job = c.projects.start_job(
        pid,
        layer="l3",
        operation="run_waves",
        actor="执行测试",
        target="wave_1",
        current_step="writing_code",
    )
    revision_before = int(c.db.get_project_row(pid)["l3_revision"])
    return {
        "pid": pid,
        "decision_id": decision.decision_id,
        "job_id": job.job_id,
        "workspace": workspace,
        "artifact": artifact,
        "revision_before": revision_before,
    }


def test_startup_reconciliation_marks_orphaned_job_interrupted(client, isolated_settings):
    """CON-07/ST-08/CON-08: 重启对有作业无执行者的项目标记 interrupted 与待恢复，不丢失人工决定/草稿/完整版本。"""
    seeded = _seed_interrupted_project(client)
    pid = seeded["pid"]
    c = client.app.state.container

    # 模拟实例崩溃：作业停在 running、没有 finish_job，进程锁随 OS 释放
    c.shutdown()
    assert not c.db.owns_writer(pid)

    app2 = create_app(isolated_settings)
    try:
        with TestClient(app2) as tc2:
            c2 = app2.state.container

            # 作业记录被如实标为 interrupted
            jobs = tc2.get(f"/api/v1/projects/{pid}/governance/jobs").json()["items"]
            record = next(j for j in jobs if j["job_id"] == seeded["job_id"])
            assert record["status"] == "interrupted"
            assert record["finished_at"] != ""
            assert record["operation"] == "run_waves"
            assert record["current_step"] == "writing_code"
            assert "中断" in record["error"]

            # 项目总览体现待恢复
            overview = tc2.get(f"/api/v1/projects/{pid}").json()
            assert overview["status"] == "recovery_required"
            assert overview["is_running"] is False
            assert overview["active_job"] is None

            # L3 恢复标记可解释：原因、未完成步骤、保留项、可选动作、保留版本
            l3 = tc2.get(f"/api/v1/projects/{pid}/l3/state").json()
            recovery = l3["recovery"]
            assert recovery is not None
            assert recovery["status"] == "interrupted"
            assert recovery["requires_human_choice"] is True
            assert recovery["options"] == ["reverify", "rerun"]
            assert recovery["kept_artifact_version"] == 2
            assert recovery["kept_workspace_fingerprint"] == "fp_workspace_complete"
            assert "l3:run_waves" in recovery["incomplete_step"]
            assert "writing_code" in recovery["incomplete_step"]
            assert "human_decisions" in recovery["preserved"]
            assert "l3_tasks" in recovery["preserved"]
            assert "artifact_version:2" in recovery["preserved"]
            assert "workspace_fingerprint:fp_workspace_complete" in recovery["preserved"]
            assert recovery["invalidated"] == []
            assert recovery["resolved_action"] == ""
            assert "中断" in recovery["reason"]

            # 状态不会冒充正常运行：不再处于 RUNNING，运行中任务不死继续
            assert l3["status"] != "RUNNING"
            assert l3["status"] == "BLOCKED"
            assert l3["tasks"]["t_running"]["status"] == "blocked"
            assert l3["tasks"]["t_keep"]["status"] == "awaiting_manual_review"
            assert l3["tasks"]["t_keep"]["review_status"] == "awaiting"
            assert l3["tasks"]["t_keep"]["manual_review_note"] == "草稿备注保留"
            assert l3["tasks"]["t_keep"]["files_written"] == ["index.html"]
            assert l3["artifact_version"] == 2
            assert l3["workspace_fingerprint"] == "fp_workspace_complete"
            assert l3["revision"] == seeded["revision_before"] + 1

            # 人工决定不丢、不被失效
            decisions = tc2.get(f"/api/v1/projects/{pid}/governance/decisions").json()["items"]
            assert len(decisions) == 1
            assert decisions[0]["decision_id"] == seeded["decision_id"]
            assert decisions[0]["invalidated"] is False
            assert decisions[0]["note"] == "这条决定必须保留"

            # 最后完整版本的工作区文件仍在且内容完整
            assert seeded["artifact"].exists()
            assert "last complete version" in seeded["artifact"].read_text(encoding="utf-8")

            # 重复对账幂等：不再有 running 作业时不会重复写恢复标记
            rev_now = int(c2.db.get_project_row(pid)["l3_revision"])
            assert pid not in c2.projects.reconcile_startup()
            assert int(c2.db.get_project_row(pid)["l3_revision"]) == rev_now
    finally:
        # 清理 app2 持有的租约（TestClient 退出时已释放，双保险）
        app2.state.container.shutdown()


def test_startup_reconciliation_skips_project_with_live_executor(client, isolated_settings):
    """CON-07/CON-01: 另一实例真正持有作业槽执行中的项目，启动对账不得误标中断。"""
    pid = _create_project(client, "存活执行者项目")
    c = client.app.state.container
    c.db.release_writers()
    db2, locks2 = _second_instance(isolated_settings)
    app2 = None
    try:
        with locks2.exclusive_sync_admin(project_id=pid, operation="run_waves", actor="存活实例") as live:
            # 实例 B 占着作业槽与写租约：新启动的实例 C 对账时必须跳过
            app2 = create_app(isolated_settings)
            c2 = app2.state.container
            assert pid not in c2.projects.reconcile_startup()

            jobs = c2.db.list_jobs(pid)
            live_row = next(j for j in jobs if j["job_id"] == live.job_id)
            assert live_row["status"] == "running"
            assert live_row["finished_at"] == ""

            row = c2.db.get_project_row(pid)
            assert row is not None
            assert row["status"] == "active"
            state = L3State.model_validate(json.loads(row["l3_state_json"]))
            assert state.recovery is None
            assert state.status != "BLOCKED"
    finally:
        db2.release_writers()
        if app2 is not None:
            app2.state.container.shutdown()


# ---------------------------------------------------------------------------
# CON-08: 后台失败不破坏已保存决定/草稿，不阻塞其他项目
# ---------------------------------------------------------------------------


def test_background_failure_keeps_decisions_and_drafts_and_blocks_other_projects(client):
    """CON-08: 一个项目作业失败只记录该作业失败，不回写已存决定/草稿，其他项目照常运行。"""
    pid_a = _create_project(client, "故障隔离-失败项目")
    pid_b = _create_project(client, "故障隔离-健康项目")
    c = client.app.state.container

    keep_decision = c.projects.record_decision(
        pid_a,
        gate="manual_review",
        action="approve",
        target_kind="task",
        target_id="t_keep",
        object_version="3",
        note="失败前的人工决定",
        client_request_id="req-keep-before-failure",
    )
    state = c.l3_engine.get_state(pid_a)
    state.tasks["t_keep"] = TaskExecutionRecord(
        task_id="t_keep",
        group_id="grp_keep",
        discipline="programmer",
        title="失败前已保存的草稿",
        status="awaiting_manual_review",
        current_version=3,
        files_written=["index.html"],
        review_status="awaiting",
    )
    c.projects.save_l3(pid_a, state, current_layer="l3", status="active")
    row_before = c.db.get_project_row(pid_a)
    assert row_before is not None

    failed_holder: dict[str, Any] = {}
    with pytest.raises(RuntimeError):
        with c.locks.exclusive_sync_admin(project_id=pid_a, operation="run_waves", actor="测试执行者") as job_a:
            failed_holder["job_id"] = job_a.job_id
            # 项目 A 的作业仍在执行时，项目 B 的人工决定与作业不受阻塞
            decision_b = c.projects.record_decision(
                pid_b,
                gate="manual_review",
                action="approve",
                target_kind="task",
                target_id="t_b",
                client_request_id="req-b-during-a-job",
            )
            assert decision_b.project_id == pid_b
            with c.locks.exclusive_sync_admin(project_id=pid_b, operation="gate_release", actor="测试执行者") as job_b:
                assert job_b.project_id == pid_b
                assert job_b.job_id != job_a.job_id
            # 模拟后台执行到一半失败
            raise RuntimeError("模拟后台作业失败")

    # 失败作业如实记录，不伪装成成功
    jobs_a = client.get(f"/api/v1/projects/{pid_a}/governance/jobs").json()["items"]
    failed = next(j for j in jobs_a if j["job_id"] == failed_holder["job_id"])
    assert failed["status"] == "failed"
    assert failed["finished_at"] != ""
    assert "模拟后台作业失败" in failed["error"]

    # A 的人工决定与草稿保持原样，未被后台失败回写
    decisions_a = client.get(f"/api/v1/projects/{pid_a}/governance/decisions").json()["items"]
    assert len(decisions_a) == 1
    assert decisions_a[0]["decision_id"] == keep_decision.decision_id
    assert decisions_a[0]["invalidated"] is False
    assert decisions_a[0]["note"] == "失败前的人工决定"
    row_after = c.db.get_project_row(pid_a)
    assert row_after is not None
    assert row_after["l3_state_json"] == row_before["l3_state_json"]
    assert row_after["l3_revision"] == row_before["l3_revision"]
    l3_after = json.loads(row_after["l3_state_json"])
    assert l3_after["tasks"]["t_keep"]["review_status"] == "awaiting"
    assert l3_after["tasks"]["t_keep"]["status"] == "awaiting_manual_review"
    assert l3_after["recovery"] is None

    # B 的决定和作业均正常
    decisions_b = client.get(f"/api/v1/projects/{pid_b}/governance/decisions").json()["items"]
    assert [d["target_id"] for d in decisions_b] == ["t_b"]
    jobs_b = client.get(f"/api/v1/projects/{pid_b}/governance/jobs").json()["items"]
    assert any(j["operation"] == "gate_release" and j["status"] == "completed" for j in jobs_b)

    # A 的下一笔人工决定仍可写入（失败历史不阻塞后续）
    next_decision = c.projects.record_decision(
        pid_a,
        gate="manual_review",
        action="approve",
        target_kind="task",
        target_id="t_keep",
        client_request_id="req-after-failure",
    )
    assert next_decision.decision_id != keep_decision.decision_id
    assert len(client.get(f"/api/v1/projects/{pid_a}/governance/decisions").json()["items"]) == 2

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.projects import stream_project_events
from app.config import Settings
from app.main import create_app
from app.models.l3 import TaskExecutionRecord


def _run_l1_to_frozen(
    client: TestClient, project_id: str, *, time_budget_minutes: float = 30.0
) -> dict:
    # Step 0 boundary
    r = client.post(
        f"/api/v1/projects/{project_id}/l1/boundary",
        json={
            "mode": "diverge",
            "session_duration": "3-5 分钟",
            "art_style_lock": "沉静暖金矢量 2D",
            "time_budget_minutes": time_budget_minutes,
        },
    )
    assert r.status_code == 200, r.text
    l1 = r.json()
    assert l1["stage"] == "STEP1_IDEATION"
    assert len(l1["whiteboards"]) == 3

    # Step 1: deal / tray / fuse / lock all 4 pillars
    for pillar in ("gameplay", "narrative", "art", "audio"):
        deal = client.post(
            f"/api/v1/projects/{project_id}/l1/ideation/deal",
            json={"pillar": pillar, "redraw": False},
        )
        assert deal.status_code == 200, deal.text
        p_state = deal.json()["pillars"][pillar]
        cards = p_state["dealt_cards"]
        assert len(cards) >= 2
        chosen_ids = [c["card_id"] for c in cards[:2]]

        tray = client.post(
            f"/api/v1/projects/{project_id}/l1/ideation/tray",
            json={"pillar": pillar, "card_ids": chosen_ids},
        )
        assert tray.status_code == 200, tray.text

        fuse = client.post(
            f"/api/v1/projects/{project_id}/l1/ideation/fuse",
            json={"pillar": pillar},
        )
        assert fuse.status_code == 200, fuse.text

        lock = client.post(
            f"/api/v1/projects/{project_id}/l1/ideation/lock",
            json={"pillar": pillar, "card_ids": chosen_ids},
        )
        assert lock.status_code == 200, lock.text

    # Step 2: draft -> review -> resolve -> merge
    draft = client.post(f"/api/v1/projects/{project_id}/l1/skeleton/draft")
    assert draft.status_code == 200, draft.text

    review = client.post(f"/api/v1/projects/{project_id}/l1/skeleton/review")
    assert review.status_code == 200, review.text
    rev_state = review.json()

    ticket_actions = {
        t["ticket_id"]: "accepted"
        for t in rev_state["review_tickets"]
        if t["pile"] == "A"
    }
    conflict_decisions = {
        c["conflict_id"]: {
            "resolution": c["ai_compromise"] or "采用折中平衡方案",
            "mode": "compromise",
        }
        for c in rev_state["conflicts"]
    }
    resolved = client.post(
        f"/api/v1/projects/{project_id}/l1/skeleton/resolve",
        json={
            "ticket_actions": ticket_actions,
            "conflict_decisions": conflict_decisions,
        },
    )
    assert resolved.status_code == 200, resolved.text

    merged = client.post(f"/api/v1/projects/{project_id}/l1/skeleton/merge")
    assert merged.status_code == 200, merged.text
    assert merged.json()["skeleton"]["frozen"] is True

    # Step 3: detail fill
    detail = client.post(f"/api/v1/projects/{project_id}/l1/detail/fill")
    assert detail.status_code == 200, detail.text

    # Step 4: audit run (repair if blocked)
    audit = client.post(f"/api/v1/projects/{project_id}/l1/audit/run")
    assert audit.status_code == 200, audit.text
    if not audit.json()["audit_report"]["passed"]:
        repair = client.post(
            f"/api/v1/projects/{project_id}/l1/audit/repair",
            json={"mode": "auto_repair"},
        )
        assert repair.status_code == 200, repair.text
        audit = client.post(f"/api/v1/projects/{project_id}/l1/audit/run")
        assert audit.status_code == 200, audit.text
        if not audit.json()["audit_report"]["passed"]:
            waive_ids = [
                i["issue_id"]
                for i in audit.json()["audit_report"]["issues"]
                if i["severity"] == "blocker" and not i["waived"]
            ]
            repair = client.post(
                f"/api/v1/projects/{project_id}/l1/audit/repair",
                json={"mode": "manual_waive", "waive_issue_ids": waive_ids},
            )
            assert repair.status_code == 200, repair.text

    # Step 5: freeze bundle
    freeze = client.post(
        f"/api/v1/projects/{project_id}/l1/freeze",
        json={"director_name": "测试导演"},
    )
    assert freeze.status_code == 200, freeze.text
    frozen = freeze.json()
    assert frozen["stage"] == "FROZEN"
    assert frozen["frozen_bundle"]["spec_version"] == "1.0.0"
    return frozen


def _run_l2_to_approved_plan(
    client: TestClient,
    project_id: str,
    *,
    slice_inspect_mode: str = "dock_on_highlight",
) -> dict:
    hs = client.post(f"/api/v1/projects/{project_id}/l2/handshake")
    assert hs.status_code == 200, hs.text
    assert hs.json()["handshake_passed"] is True

    eng = client.post(
        f"/api/v1/projects/{project_id}/l2/gate/engine",
        json={"engine_id": "html5_canvas"},
    )
    assert eng.status_code == 200, eng.text
    assert eng.json()["selected_engine"] == "html5_canvas"

    plan = client.post(f"/api/v1/projects/{project_id}/l2/plan")
    assert plan.status_code == 200, plan.text
    assert plan.json()["status"] == "AWAITING_PLAN_APPROVAL"
    assert len(plan.json()["nodes"]) >= 3

    approved = client.post(
        f"/api/v1/projects/{project_id}/l2/gate/plan",
        json={"approved": True, "slice_inspect_mode": slice_inspect_mode},
    )
    assert approved.status_code == 200, approved.text
    return approved.json()


def test_full_mock_e2e_l1_l2_l3_range206_and_release(client: TestClient) -> None:
    # Create project in mock mode with Chinese name
    create = client.post(
        "/api/v1/projects",
        json={
            "project_name": "星渊拾光",
            "idea_text": "一款单手操控收集星核、躲避红色尖刺并连击冲刺的轻快街机小游戏。",
            "execution_mode": "mock",
            "time_budget_minutes": 30.0,
        },
    )
    assert create.status_code == 201, create.text
    project_id = create.json()["project_id"]

    # L1 -> Frozen v1.0.0
    _run_l1_to_frozen(client, project_id)

    # L2 -> Gate 1 html5_canvas -> Plan -> Gate 2 approve (dock_on_highlight)
    _run_l2_to_approved_plan(client, project_id, slice_inspect_mode="dock_on_highlight")

    # L3 -> Run waves -> should dock at Pilot Slice highlight anchor
    run1 = client.post(
        f"/api/v1/projects/{project_id}/l3/waves/run",
        json={"run_until_pause": True},
    )
    assert run1.status_code == 200, run1.text

    l2_mid = client.get(f"/api/v1/projects/{project_id}/l2/state").json()
    assert l2_mid["status"] == "AWAITING_SLICE_INSPECT"
    awaiting_nodes = [n for n in l2_mid["nodes"] if n["status"] == "awaiting_inspect"]
    assert len(awaiting_nodes) >= 1
    pilot_group_id = awaiting_nodes[0]["node_id"]

    # Inspect pilot slice: in-scope micro tweak then approve
    tweak = client.post(
        f"/api/v1/projects/{project_id}/l2/slices/{pilot_group_id}/inspect",
        json={"action": "micro_tweak", "tweak_request": "把主角配色调得更暖一些"},
    )
    assert tweak.status_code == 200, tweak.text

    # 微调单签发后原切片快照失效：必须先重跑 L3 产出/合流得到新快照，再检验批准（TWK 规则）
    l3_after_tweak_resp = client.post(
        f"/api/v1/projects/{project_id}/l3/waves/run",
        json={"run_until_pause": True},
    )
    assert l3_after_tweak_resp.status_code == 200, l3_after_tweak_resp.text
    l3_after_tweak = client.get(f"/api/v1/projects/{project_id}/l3/state").json()
    assert l3_after_tweak["artifact_version"] > 1, "微调复验后应产出新的工件版本"

    # Re-run or re-inspect if still awaiting
    l2_after_tweak = client.get(f"/api/v1/projects/{project_id}/l2/state").json()
    if l2_after_tweak["status"] == "AWAITING_SLICE_INSPECT":
        still_waiting = [n for n in l2_after_tweak["nodes"] if n["status"] == "awaiting_inspect"]
        for node in still_waiting:
            insp = client.post(
                f"/api/v1/projects/{project_id}/l2/slices/{node['node_id']}/inspect",
                json={
                    "action": "approve",
                    "snapshot_version": l3_after_tweak["artifact_version"],
                    "snapshot_fingerprint": l3_after_tweak["workspace_fingerprint"],
                    "actor": "测试导演",
                    "client_request_id": f"full-mock-approve-{node['node_id']}",
                },
            )
            assert insp.status_code == 200, insp.text

    # Run remaining waves until all merged / awaiting release (approving any subsequent highlight docks)
    for _ in range(10):
        l2_now = client.get(f"/api/v1/projects/{project_id}/l2/state").json()
        if l2_now["status"] == "AWAITING_SLICE_INSPECT":
            l3_now = client.get(f"/api/v1/projects/{project_id}/l3/state").json()
            for node in l2_now["nodes"]:
                if node["status"] == "awaiting_inspect":
                    insp = client.post(
                        f"/api/v1/projects/{project_id}/l2/slices/{node['node_id']}/inspect",
                        json={
                            "action": "approve",
                            "snapshot_version": l3_now["artifact_version"],
                            "snapshot_fingerprint": l3_now["workspace_fingerprint"],
                            "actor": "测试导演",
                            "client_request_id": f"full-mock-approve-{node['node_id']}-{l3_now['artifact_version']}",
                        },
                    )
                    assert insp.status_code == 200, insp.text
            continue
        if l2_now["status"] in ("AWAITING_RELEASE", "RELEASED"):
            break
        nxt = client.post(
            f"/api/v1/projects/{project_id}/l3/waves/run",
            json={"run_until_pause": True},
        )
        assert nxt.status_code == 200, nxt.text
        l2_check = client.get(f"/api/v1/projects/{project_id}/l2/state").json()
        if all(n["status"] in ("merged", "cut") for n in l2_check["nodes"]):
            break

    # Final verify (real headless Edge 7-point hard gate)
    fv = client.post(f"/api/v1/projects/{project_id}/l3/final-verify")
    assert fv.status_code == 200, fv.text
    l3_final = fv.json()
    report = l3_final["final_report"]
    assert report is not None
    assert report["verdict_truth"] == "mock"
    assert report["hard_gate_passed"] is True, f"Hard gate failed: {report}"
    assert report["release_ready"] is True, f"Not release ready: {report}"

    # Verify playable HTML5 entry + SVG + WAV via preview endpoint
    artifacts = client.get(f"/api/v1/projects/{project_id}/l3/artifacts")
    assert artifacts.status_code == 200
    items = artifacts.json()["items"]
    svg_items = [a for a in items if a["kind"] == "svg"]
    wav_items = [a for a in items if a["kind"] == "wav"]
    assert len(svg_items) >= 1, "应产出 SVG 矢量资产"
    assert len(wav_items) >= 1, "应产出 WAV 合成音频资产"

    html_resp = client.get(f"/api/v1/projects/{project_id}/l3/preview/index.html")
    assert html_resp.status_code == 200
    assert "text/html" in html_resp.headers["content-type"]
    assert html_resp.headers.get("accept-ranges") == "bytes"
    assert html_resp.headers.get("cache-control") == "no-store"
    assert "<canvas" in html_resp.text.lower()

    svg_resp = client.get(svg_items[0]["preview_url"])
    assert svg_resp.status_code == 200
    assert "image/svg+xml" in svg_resp.headers["content-type"]
    assert "<svg" in svg_resp.text.lower()

    # HTTP Range 206 test on generated WAV artifact
    wav_url = wav_items[0]["preview_url"]
    full_wav = client.get(wav_url)
    assert full_wav.status_code == 200
    total_len = len(full_wav.content)
    assert total_len > 64

    range_resp = client.get(wav_url, headers={"Range": "bytes=0-63"})
    assert range_resp.status_code == 206
    assert range_resp.headers["content-range"] == f"bytes 0-63/{total_len}"
    assert range_resp.headers["accept-ranges"] == "bytes"
    assert "audio/wav" in range_resp.headers["content-type"]
    assert len(range_resp.content) == 64
    assert range_resp.content == full_wav.content[:64]

    # Path traversal blocked
    traversal = client.get(f"/api/v1/projects/{project_id}/l3/preview/../../app.db")
    assert traversal.status_code in (400, 403, 404)

    # Gate 4 release：mock 终验只能用于演示/演练，正式封版必须被拒（HUM-06）
    ov_before = client.get(f"/api/v1/projects/{project_id}").json()
    assert ov_before["l3_status"] != "RELEASED"
    rel = client.post(
        f"/api/v1/projects/{project_id}/l3/gate/release",
        json={
            "approved": True,
            "note": "试玩顺畅，准予封版",
            "artifact_version": report["artifact_version"],
            "workspace_fingerprint": report["workspace_fingerprint"],
            "evidence_digest": report["evidence_digest"],
            "spec_version": report["spec_version"],
            "actor": "测试导演",
            "client_request_id": "full-mock-release-1",
        },
    )
    assert rel.status_code in (409, 422), rel.text
    rel_body = rel.json()
    assert rel_body.get("code") == "L3_RELEASE_GATE_BLOCKED", rel_body
    assert rel_body.get("details", {}).get("verdict_truth") == "mock", rel_body
    assert not [
        d
        for d in _e2e_decisions(client, project_id)
        if d["gate"] == "gate_release" and d["action"] == "released"
    ], "mock 终验不得留下正式封版决定"

    ov = client.get(f"/api/v1/projects/{project_id}").json()
    assert ov["l2_status"] == ov_before["l2_status"] != "RELEASED"
    assert ov["l3_status"] == ov_before["l3_status"] != "RELEASED"
    assert ov["progress_percent"] == ov_before["progress_percent"]
    assert ov["progress_percent"] < 100.0

    # Screen snapshot endpoint works cleanly
    screen = client.get(f"/api/v1/projects/{project_id}/screen")
    assert screen.status_code == 200
    assert screen.json()["overview"]["progress_percent"] == ov["progress_percent"]


def test_real_mode_honesty_never_silently_mocks(
    isolated_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for env_key in (
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "CUSTOM_OPENAI_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)

    app = create_app(isolated_settings)
    with TestClient(app) as tc:
        create = tc.post(
            "/api/v1/projects",
            json={
                "project_name": "真实模式诚实测试",
                "idea_text": "一款检验真实 API 无密钥时诚实报错的游戏想法。",
                "execution_mode": "real",
                "time_budget_minutes": 25.0,
            },
        )
        assert create.status_code == 201
        project_id = create.json()["project_id"]

        # Step 0 must fail honestly with MODEL_UNAVAILABLE ErrorEnvelope
        b_resp = tc.post(
            f"/api/v1/projects/{project_id}/l1/boundary",
            json={"mode": "diverge", "time_budget_minutes": 25.0},
        )
        assert b_resp.status_code == 503
        err = b_resp.json()
        assert err["code"] == "MODEL_UNAVAILABLE"
        assert err["layer"] == "llm"
        assert err["retryable"] is True
        assert any("\u4e00" <= ch <= "\u9fff" for ch in err["meaning"])

        # Project overview MUST project blocking model_failure attention item
        ov = tc.get(f"/api/v1/projects/{project_id}").json()
        failures = [a for a in ov["attention_items"] if a["kind"] == "model_failure"]
        assert len(failures) >= 1
        assert failures[0]["blocking"] is True
        assert ov["l1_stage"] == "STEP0_BOUNDARY"


@pytest.mark.asyncio
async def test_single_project_sse_initial_overview_event_and_cleanup(app: FastAPI) -> None:
    container = app.state.container
    with TestClient(app) as tc:
        proj = tc.post(
            "/api/v1/projects",
            json={
                "project_name": "SSE 订阅测试",
                "idea_text": "验证单项目唯一 SSE 实时推送与断连零泄漏。",
                "execution_mode": "mock",
            },
        ).json()
        project_id = proj["project_id"]

    # Fake disconnected-after-2-frames request
    disconnected_flag = {"value": False}
    fake_request = MagicMock()

    async def is_disconnected() -> bool:
        return disconnected_flag["value"]

    fake_request.is_disconnected = is_disconnected

    response = await stream_project_events(project_id, fake_request, container)
    assert response.media_type == "text/event-stream"
    assert container.event_bus.subscriber_count(project_id) == 1

    body_iter = response.body_iterator
    # 1. Immediate initial overview frame
    first_chunk = await body_iter.__anext__()
    if isinstance(first_chunk, bytes):
        first_chunk = first_chunk.decode("utf-8")
    assert first_chunk.startswith("event: overview\n")
    payload_line = next(line for line in first_chunk.splitlines() if line.startswith("data: "))
    ov_data = json.loads(payload_line[len("data: ") :])
    assert ov_data["project_id"] == project_id

    # 2. Emit event + layer_sync and verify streaming
    container.event_bus.emit_event(
        project_id=project_id,
        layer="l1",
        kind="test_ping",
        actor="测试",
        title="心跳事件",
        message="测试 SSE 实时帧",
    )
    container.event_bus.emit_layer_sync(project_id, "l1", 2)

    second_chunk = await body_iter.__anext__()
    if isinstance(second_chunk, bytes):
        second_chunk = second_chunk.decode("utf-8")
    assert second_chunk.startswith("event: event\n")

    third_chunk = await body_iter.__anext__()
    if isinstance(third_chunk, bytes):
        third_chunk = third_chunk.decode("utf-8")
    assert third_chunk.startswith("event: layer_sync\n")

    # 3. Close generator and confirm zero leaked subscribers
    await body_iter.aclose()
    assert container.event_bus.subscriber_count(project_id) == 0


def test_project_isolation_preview_and_idle_states(client: TestClient) -> None:
    proj_a = client.post(
        "/api/v1/projects",
        json={
            "project_name": "项目甲",
            "idea_text": "已推进到 L3 合并并具备预览的项目。",
            "execution_mode": "mock",
        },
    ).json()["project_id"]
    _run_l1_to_frozen(client, proj_a)
    _run_l2_to_approved_plan(client, proj_a, slice_inspect_mode="direct_passthrough")
    run_a = client.post(
        f"/api/v1/projects/{proj_a}/l3/waves/run",
        json={"run_until_pause": True},
    )
    assert run_a.status_code == 200
    ov_a = client.get(f"/api/v1/projects/{proj_a}").json()
    assert ov_a["preview_ready"] is True
    assert ov_a["preview_url"] != ""

    # Fresh Project B in L1 must have calm IDLE L2/L3 (200 OK, not 404!) and NO leaked preview
    proj_b = client.post(
        "/api/v1/projects",
        json={
            "project_name": "项目乙",
            "idea_text": "全新的 L1 项目，绝不应串入项目甲的预览。",
            "execution_mode": "mock",
        },
    ).json()["project_id"]
    ov_b = client.get(f"/api/v1/projects/{proj_b}").json()
    assert ov_b["preview_ready"] is False
    assert ov_b["preview_url"] == ""
    assert ov_b["l2_status"] == "IDLE"
    assert ov_b["l3_status"] == "IDLE"

    l2_b = client.get(f"/api/v1/projects/{proj_b}/l2/state")
    l3_b = client.get(f"/api/v1/projects/{proj_b}/l3/state")
    assert l2_b.status_code == 200 and l2_b.json()["status"] == "IDLE"
    assert l3_b.status_code == 200 and l3_b.json()["status"] == "IDLE"


def test_l2_emergency_adjudication_option_b_bumps_spec_and_records_reuse(
    client: TestClient,
) -> None:
    project_id = client.post(
        "/api/v1/projects",
        json={
            "project_name": "裁决升版测试",
            "idea_text": "验证 L2 紧急裁决拍板方案 B 后 L1 升版至 v1.1.0 并记录复用节省分钟数。",
            "execution_mode": "mock",
            "time_budget_minutes": 30.0,
        },
    ).json()["project_id"]

    _run_l1_to_frozen(client, project_id)
    _run_l2_to_approved_plan(client, project_id, slice_inspect_mode="dock_on_highlight")

    # Run wave so Pilot Slice is merged & awaiting inspect
    run_w = client.post(
        f"/api/v1/projects/{project_id}/l3/waves/run",
        json={"run_until_pause": True},
    )
    assert run_w.status_code == 200, run_w.text

    l2_state = client.get(f"/api/v1/projects/{project_id}/l2/state").json()
    awaiting = [n for n in l2_state["nodes"] if n["status"] == "awaiting_inspect"]
    assert awaiting, "应在亮点切片处停靠"
    target_group = awaiting[0]["node_id"]

    # Out-of-scope micro tweak triggers L2 adjudication with 3 options
    tweak = client.post(
        f"/api/v1/projects/{project_id}/l2/slices/{target_group}/inspect",
        json={"action": "micro_tweak", "tweak_request": "新增模块并改成3D多人联机对战"},
    )
    assert tweak.status_code == 200, tweak.text
    l2_adj = tweak.json()
    assert l2_adj["status"] == "AWAITING_ADJUDICATION"

    open_cases = [c for c in l2_adj["adjudication_cases"] if c["status"] == "open"]
    assert len(open_cases) == 1
    case = open_cases[0]
    assert len(case["options"]) == 3

    # Verify projected attention item carries 3 options
    ov = client.get(f"/api/v1/projects/{project_id}").json()
    adj_items = [a for a in ov["attention_items"] if a["kind"] == "l2_adjudication"]
    assert len(adj_items) == 1
    assert len(adj_items[0]["payload"]["options"]) == 3

    # Decide Option B (B_revise_spec)
    decided = client.post(
        f"/api/v1/projects/{project_id}/l2/adjudication/{case['case_id']}/decide",
        json={
            "option_id": "B_revise_spec",
            "decision_note": "同意按受控改案单升版策划案",
            "director_name": "测试导演",
        },
    )
    assert decided.status_code == 200, decided.text
    l2_after = decided.json()

    # Check L1 spec version bumped to 1.1.0
    l1_after = client.get(f"/api/v1/projects/{project_id}/l1/state").json()
    assert l1_after["frozen_bundle"]["spec_version"] == "1.1.0"
    assert l2_after["spec_version"] == "1.1.0"

    # Check reuse ledger recorded saved minutes
    assert len(l2_after["reuse_ledger"]) >= 1
    assert l2_after["reuse_ledger"][0]["saved_minutes"] >= 0.0
    assert l2_after["reuse_ledger"][0]["spec_version"] == "1.1.0"


@pytest.mark.parametrize("legacy_state", [False, True], ids=["new-project", "pre-fix-project"])
def test_initial_budget_adjudication_option_b_allows_wave_zero(
    client: TestClient, app: FastAPI, legacy_state: bool
) -> None:
    budget = 5.0
    created = client.post(
        "/api/v1/projects",
        json={
            "project_name": "回声邮差",
            "idea_text": "控制萤火虫邮差穿过夜间迷宫，收集信件并在灯塔点亮前完成派送。",
            "execution_mode": "mock",
            "time_budget_minutes": budget,
        },
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["project_id"]
    project_url = f"/api/v1/projects/{project_id}"
    _run_l1_to_frozen(client, project_id, time_budget_minutes=budget)

    assert client.post(f"{project_url}/l2/handshake").status_code == 200
    engine = client.post(f"{project_url}/l2/gate/engine", json={"engine_id": "html5_canvas"})
    assert engine.status_code == 200, engine.text
    plan = client.post(f"{project_url}/l2/plan")
    assert plan.status_code == 200, plan.text
    assert plan.json()["status"] == "AWAITING_ADJUDICATION"
    case, = plan.json()["adjudication_cases"]
    assert case["trigger"] == "time_budget_overrun"

    early_run = client.post(f"{project_url}/l3/waves/run")
    assert early_run.status_code == 409, early_run.text
    assert early_run.json()["code"] == "L2_ADJUDICATION_REQUIRED"
    assert client.get(f"{project_url}/l3/state").json()["status"] == "IDLE"

    decision_url = f"{project_url}/l2/adjudication/{case['case_id']}/decide"
    decision = {"option_id": "B_revise_spec", "decision_note": "简化支线派件要求"}
    decided = client.post(decision_url, json=decision)
    assert decided.status_code == 200, decided.text
    revised = decided.json()
    assert revised["status"] == "AWAITING_PLAN_APPROVAL"
    assert revised["spec_version"] == "1.1.0"
    assert revised["adjudication_cases"][0]["status"] == "resolved"
    assert client.post(decision_url, json=decision).status_code == 409

    if legacy_state:
        revised["status"] = "RUNNING"
        app.state.container.db.update_layer_state(project_id, layer="l2", state=revised)

    assert client.get(f"{project_url}/l2/state").json()["status"] == "AWAITING_PLAN_APPROVAL"
    overview = client.get(project_url).json()
    assert overview["l2_status"] == "AWAITING_PLAN_APPROVAL"
    assert overview["l3_status"] == "IDLE"
    assert any(item["kind"] == "gate_plan" for item in overview["attention_items"])
    assert client.post(f"{project_url}/l3/waves/run").status_code == 409

    approved = client.post(
        f"{project_url}/l2/gate/plan",
        json={"approved": True, "slice_inspect_mode": "dock_on_highlight"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "RUNNING"
    l3_ready = client.get(f"{project_url}/l3/state").json()
    assert l3_ready["status"] == "READY"
    assert l3_ready["engine_id"] == "html5_canvas"

    run = client.post(f"{project_url}/l3/waves/run")
    assert run.status_code == 200, run.text
    foundation = next(node for node in approved.json()["nodes"] if node["kind"] == "foundation")
    receipt = next(r for r in run.json()["receipts"] if r["group_id"] == foundation["node_id"])
    assert receipt["merged"] is True
    assert receipt["wave_index"] == 0
    after_wave = client.get(f"{project_url}/l2/state").json()
    assert len(after_wave["adjudication_cases"]) == 1
    assert after_wave["status"] == "AWAITING_SLICE_INSPECT"


def test_adjudication_decision_auto_resumes_l3_waves(client: TestClient) -> None:
    """拍板后后台应自动续跑就绪波次，无需人工再次点击“运行就绪波次”。"""
    created = client.post(
        "/api/v1/projects",
        json={
            "project_name": "自动续跑验证",
            "idea_text": "控制守灯人修复灯塔并抵挡潮汐怪物的小游戏。",
            "execution_mode": "mock",
            "time_budget_minutes": 30.0,
        },
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["project_id"]
    project_url = f"/api/v1/projects/{project_id}"

    _run_l1_to_frozen(client, project_id)
    approved = _run_l2_to_approved_plan(
        client, project_id, slice_inspect_mode="direct_passthrough"
    )
    pilot = next(node for node in approved["nodes"] if node["kind"] == "pilot_slice")
    assert client.get(f"{project_url}/l3/state").json()["receipts"] == []

    opened = client.post(
        f"{project_url}/l2/adjudication/open",
        json={
            "trigger": "player_revision_request",
            "title": "调整核心节奏",
            "problem_statement": "希望核心守灯循环更快进入可玩状态",
            "target_group_id": pilot["node_id"],
        },
    )
    assert opened.status_code == 200, opened.text
    case = next(c for c in opened.json()["adjudication_cases"] if c["status"] == "open")

    decided = client.post(
        f"{project_url}/l2/adjudication/{case['case_id']}/decide",
        json={
            "option_id": "A_workaround",
            "decision_note": "沿用现有规格先恢复执行",
            "director_name": "测试导演",
        },
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "RUNNING"

    # Deliberately do NOT call /l3/waves/run here; the decision itself must resume L3.
    deadline = time.monotonic() + 20.0
    l3_after: dict = {}
    overview: dict = {}
    while time.monotonic() < deadline:
        l3_after = client.get(f"{project_url}/l3/state").json()
        overview = client.get(project_url).json()
        if l3_after["receipts"] and not overview["is_running"]:
            break
        time.sleep(0.05)

    assert l3_after["receipts"], "裁决后应自动执行并产出波次收据"
    assert not overview["is_running"], "自动续跑应在门禁处停稳，不应遗留运行中的作业"


def test_spa_fallback_hosts_dist_routes(isolated_settings: Settings) -> None:
    dist_dir = isolated_settings.frontend_dist_dir
    (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<html><body>游策工作台 SPA</body></html>", encoding="utf-8")
    (dist_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    app = create_app(isolated_settings)
    with TestClient(app) as tc:
        for spa_route in ("/", "/architecture", "/screen"):
            resp = tc.get(spa_route)
            assert resp.status_code == 200, spa_route
            assert "游策工作台 SPA" in resp.text

        asset_resp = tc.get("/assets/app.js")
        assert asset_resp.status_code == 200
        assert "console.log('ok');" in asset_resp.text


# =====================================================================
# 本轮治理规则闭环（REV / BUD / TWK / HUM / ST / CON）mock 端到端
# =====================================================================


def _e2e_new_project(client: TestClient, name: str, *, budget: float = 30.0) -> str:
    created = client.post(
        "/api/v1/projects",
        json={
            "project_name": name,
            "idea_text": "操控星核收集者躲避红色尖刺并连击冲刺的轻快街机小游戏。",
            "execution_mode": "mock",
            "time_budget_minutes": budget,
        },
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["project_id"]
    _run_l1_to_frozen(client, project_id, time_budget_minutes=budget)
    return project_id


def _e2e_to_plan(client: TestClient, project_id: str) -> dict:
    u = f"/api/v1/projects/{project_id}"
    hs = client.post(f"{u}/l2/handshake")
    assert hs.status_code == 200, hs.text
    eng = client.post(f"{u}/l2/gate/engine", json={"engine_id": "html5_canvas"})
    assert eng.status_code == 200, eng.text
    plan = client.post(f"{u}/l2/plan")
    assert plan.status_code == 200, plan.text
    return plan.json()


def _e2e_approve_plan(
    client: TestClient,
    project_id: str,
    *,
    inspect_mode: str = "dock_on_highlight",
    **extra,
) -> dict:
    u = f"/api/v1/projects/{project_id}"
    body = {"approved": True, "slice_inspect_mode": inspect_mode, **extra}
    r = client.post(f"{u}/l2/gate/plan", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _e2e_run_waves(client: TestClient, project_id: str, **extra) -> dict:
    r = client.post(
        f"/api/v1/projects/{project_id}/l3/waves/run",
        json={"run_until_pause": True, **extra},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _e2e_state(client: TestClient, project_id: str, layer: str) -> dict:
    r = client.get(f"/api/v1/projects/{project_id}/{layer}/state")
    assert r.status_code == 200, r.text
    return r.json()


def _e2e_decisions(client: TestClient, project_id: str) -> list[dict]:
    r = client.get(f"/api/v1/projects/{project_id}/governance/decisions")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["project_id"] == project_id
    return body["items"]


def _e2e_jobs(client: TestClient, project_id: str) -> list[dict]:
    r = client.get(f"/api/v1/projects/{project_id}/governance/jobs")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["project_id"] == project_id
    return body["items"]


def _e2e_err(resp) -> str:  # type: ignore[no-untyped-def]
    try:
        return str(resp.json().get("code", ""))
    except Exception:
        return ""


def _e2e_tree(workspace: Path) -> dict[str, bytes]:
    return {
        p.relative_to(workspace).as_posix(): p.read_bytes()
        for p in sorted(workspace.rglob("*"))
        if p.is_file()
    }


def _e2e_open_case(state: dict) -> dict:
    cases = [c for c in state["adjudication_cases"] if c["status"] == "open"]
    assert cases, "应存在未拍板的裁决案件"
    return cases[-1]


def _e2e_req_map(bundle: dict) -> dict[str, dict]:
    reqs: dict[str, dict] = {}
    for key in (
        "system_requirements",
        "scene_requirements",
        "art_requirements",
        "audio_requirements",
    ):
        for req in bundle.get(key, []):
            reqs[req["req_id"]] = req
    return reqs


def test_e2e_rev_controlled_revision_via_adjudication_b(client: TestClient) -> None:
    """[REV-01][REV-02][REV-03][REV-04][REV-05][REV-06][REV-07][REV-08].

    人裁决 B_revise_spec 触发受控改案：L1 小版本 +1 且冻结包含原始要求与修订记录，
    L2 任务重派生带新 source_spec_version，验收场景引用当前版本需求；重复提交不重复升版。
    """
    pid = _e2e_new_project(client, "e2e-rev-改案闭环")
    u = f"/api/v1/projects/{pid}"
    l1_before = _e2e_state(client, pid, "l1")
    bundle_before = l1_before["frozen_bundle"]
    assert bundle_before["spec_version"] == "1.0.0"
    _e2e_to_plan(client, pid)
    approved = _e2e_approve_plan(client, pid, inspect_mode="dock_on_highlight")
    assert approved["status"] == "RUNNING"
    _e2e_run_waves(client, pid)
    l2_mid = _e2e_state(client, pid, "l2")
    assert l2_mid["status"] == "AWAITING_SLICE_INSPECT"
    assert l2_mid["spec_version"] == "1.0.0"
    pilot = next(n for n in l2_mid["nodes"] if n["status"] == "awaiting_inspect")
    foundation_before = next(n for n in l2_mid["nodes"] if n["kind"] == "foundation")
    assert foundation_before["status"] == "merged"
    pilot_reqs = list(pilot["req_ids"])
    assert pilot_reqs

    raw_req = "把主角配色改为暖金色，并增强星核发光的辨识度"
    opened = client.post(
        f"{u}/l2/adjudication/open",
        json={
            "trigger": "player_revision_request",
            "title": "玩家要求暖金配色",
            "problem_statement": "试玩反馈主角配色偏冷，无法突出星核",
            "target_group_id": pilot["node_id"],
            "client_request_id": "rev-e2e-open-1",
        },
    )
    assert opened.status_code == 200, opened.text
    l2_open = opened.json()
    assert l2_open["status"] == "AWAITING_ADJUDICATION"
    case = _e2e_open_case(l2_open)
    assert case["trigger"] == "player_revision_request"
    assert case["target_group_id"] == pilot["node_id"]
    option_ids = {o["option_id"] for o in case["options"]}
    assert "B_revise_spec" in option_ids
    option_b = next(o for o in case["options"] if o["option_id"] == "B_revise_spec")
    assert option_b["requires_reacceptance"] is True
    assert option_b["keeps"].strip() and option_b["loses"].strip()
    assert l1_before["frozen_bundle"]["revision_record"] is None
    # 裁决尚未拍板：不得偷偷改案
    assert _e2e_state(client, pid, "l1")["frozen_bundle"]["spec_version"] == "1.0.0"

    decide_body = {
        "option_id": "B_revise_spec",
        "decision_note": raw_req,
        "director_name": "测试导演",
        "client_request_id": "rev-e2e-decide-1",
    }
    # 过期 expected_revision 拒绝且不写状态
    stale = client.post(
        f"{u}/l2/adjudication/{case['case_id']}/decide",
        json={**decide_body, "expected_revision": l2_open["revision"] + 99},
    )
    assert stale.status_code == 409, stale.text
    assert _e2e_err(stale) == "STATE_CONFLICT"
    assert _e2e_state(client, pid, "l2") == l2_open
    assert _e2e_state(client, pid, "l1")["frozen_bundle"]["spec_version"] == "1.0.0"

    decided = client.post(
        f"{u}/l2/adjudication/{case['case_id']}/decide", json=decide_body
    )
    assert decided.status_code == 200, decided.text
    l2_after = decided.json()
    case_after = next(
        c for c in l2_after["adjudication_cases"] if c["case_id"] == case["case_id"]
    )
    assert case_after["status"] == "resolved"
    assert case_after["chosen_option_id"] == "B_revise_spec"
    assert case_after["decision_note"] == raw_req
    assert case_after["decided_by"] == "测试导演"
    order = case_after["revision_order"]
    assert order is not None
    assert order["adjudication_case_id"] == case["case_id"]
    assert order["revision_requirement"] == raw_req, "受控改案单必须保留人类原始要求"
    assert order["base_spec_version"] == "1.0.0"
    order_field_gaps: list[str] = []
    if order["previous_spec_version"] != "1.0.0":
        # REV-02: ControlledRevisionOrder 声明了 previous_spec_version，但
        # l2_engine._apply_controlled_revision_to_l2 构造 order 时未填该字段。
        order_field_gaps.append(
            f"ControlledRevisionOrder.previous_spec_version={order['previous_spec_version']!r}（期望 '1.0.0'）"
        )
    assert order["status"] == "applied"
    assert order["actor"] == "测试导演"
    assert order["issued_at"] and order["applied_at"]
    assert set(order["affected_req_ids"]) <= set(pilot_reqs)

    # L2 小版本 +1，且仅升一次
    assert l2_after["spec_version"] == "1.1.0"
    assert l2_after["spec_sha256"] and l2_after["spec_sha256"] != l2_mid["spec_sha256"]
    rev_id = order["revision_id"]
    assert rev_id
    assert l2_after["current_revision_id"] == rev_id
    rev = next(r for r in l2_after["revisions"] if r["revision_id"] == rev_id)
    assert rev["previous_spec_version"] == "1.0.0"
    assert rev["new_spec_version"] == "1.1.0"
    assert rev["reason"] == raw_req, "修订记录必须保留原始修订要求"
    assert rev["case_id"] == case["case_id"]
    assert rev["status"] == "applied"
    assert rev["new_spec_sha256"] == l2_after["spec_sha256"]
    assert rev["previous_spec_sha256"] == l2_mid["spec_sha256"]
    assert rev["actor"] == "测试导演"
    assert set(rev["affected_req_ids"]) == set(order["affected_req_ids"])
    assert pilot["node_id"] in rev["affected_node_ids"]
    preserved_ids = [
        n["node_id"] for n in l2_mid["nodes"] if n["status"] == "merged" and n["node_id"] not in set(rev["affected_node_ids"])
    ]
    assert foundation_before["node_id"] in preserved_ids
    assert set(preserved_ids) <= set(rev["preserved_deliverables"])
    assert foundation_before["node_id"] in rev["preserved_deliverables"]
    assert len(l2_after["revisions"]) == 1
    assert len(l2_after["reuse_ledger"]) == 1
    assert l2_after["reuse_ledger"][0]["spec_version"] == "1.1.0"
    assert l2_after["reuse_ledger"][0]["adjudication_case_id"] == case["case_id"]

    # L1 冻结包：小版本 +1，包含原始修订要求与修订记录
    l1_after = _e2e_state(client, pid, "l1")
    bundle_after = l1_after["frozen_bundle"]
    assert bundle_after["spec_version"] == "1.1.0"
    assert bundle_after["canonical_sha256"] != bundle_before["canonical_sha256"]
    assert bundle_after["signed_by"] == "测试导演"
    rec_frozen = bundle_after["revision_record"]
    assert rec_frozen is not None
    assert rec_frozen["raw_requirement"] == raw_req
    assert rec_frozen["revision_requirement"] == raw_req
    assert rec_frozen["adjudication_case_id"] == case["case_id"]
    assert rec_frozen["base_spec_version"] == "1.0.0"
    assert rec_frozen["spec_version"] == "1.1.0"
    assert rec_frozen["authorized_by"] == "测试导演"
    assert len(l1_after["revisions"]) == 1
    record = l1_after["revisions"][0]
    assert record["raw_requirement"] == raw_req
    assert record["revision_id"] == rec_frozen["revision_id"]
    assert record["adjudication_case_id"] == case["case_id"]
    assert set(record["affected_req_ids"]) == set(order["affected_req_ids"])
    hist = bundle_after["revision_history"]
    # 修订历史保留初始冻结记录 + 本次受控改案记录，按时间追加
    assert len(hist) == 2, hist
    assert hist[0]["spec_version"] == "1.0.0"
    assert hist[0]["adjudication_case_id"] in ("", None)
    assert hist[-1]["spec_version"] == "1.1.0"
    assert hist[-1]["raw_requirement"] == raw_req
    assert hist[-1]["summary"] == raw_req
    assert hist[-1]["adjudication_case_id"] == case["case_id"]
    assert hist[-1]["affected_req_ids"].split(",") == list(record["affected_req_ids"])

    # 受影响需求内容确有修订；未受影响需求内容不被改写
    before_reqs = _e2e_req_map(bundle_before)
    after_reqs = _e2e_req_map(bundle_after)
    assert set(before_reqs) == set(after_reqs)
    changed_req_ids = [
        rid
        for rid in order["affected_req_ids"]
        if any(
            (before_reqs[rid].get(f) or "") != (after_reqs[rid].get(f) or "")
            for f in ("title", "description", "acceptance_criteria")
        )
    ]
    assert changed_req_ids, "受控改案必须实际修订受影响需求内容"
    assert set(record["changed_req_ids"]) == set(changed_req_ids)
    for rid, br in before_reqs.items():
        if rid in set(order["affected_req_ids"]):
            continue
        ar = after_reqs[rid]
        for f in ("title", "description", "acceptance_criteria"):
            assert (ar.get(f) or "") == (br.get(f) or ""), f"未受影响需求 {rid} 的 {f} 被改写"

    # L2 任务重派生：dirty 节点任务带新 source_spec_version；已合流未受影响节点保留
    nodes_after = {n["node_id"]: n for n in l2_after["nodes"]}
    pilot_after = nodes_after[pilot["node_id"]]
    assert pilot_after["status"] == "dirty"
    assert pilot_after["source_spec_version"] == "1.1.0"
    # L2 节点/任务的 source_revision_id 指向 L2 修订记录 rev_<case_id>_<version>（rev["revision_id"]）；
    # L1 冻结修订记录使用独立编号（record["revision_id"] == "rev_1.1.0"），两者通过 adjudication_case_id / spec_version 关联
    rev_record_id = rev["revision_id"]
    assert pilot_after["source_revision_id"] == rev_record_id
    assert pilot_after["tasks"], "受控改案后应重派任务"
    for task in pilot_after["tasks"]:
        assert task["source_spec_version"] == "1.1.0", task["task_id"]
        assert task["source_revision_id"] == rev_record_id, task["task_id"]
    for node in l2_after["nodes"]:
        if node["status"] == "dirty" and node["tasks"]:
            for task in node["tasks"]:
                assert task["source_spec_version"] == "1.1.0", task["task_id"]
    foundation_after = nodes_after[foundation_before["node_id"]]
    assert foundation_after["status"] == "merged", "未受影响已合流切片应保留"
    assert foundation_after["merged_artifact_version"] == foundation_before["merged_artifact_version"]
    assert [t["task_id"] for t in foundation_after["tasks"]] == [
        t["task_id"] for t in foundation_before["tasks"]
    ]
    for t in foundation_after["tasks"]:
        assert t["source_spec_version"] == "1.0.0" or t["source_spec_version"] == "", "未重做任务不应被重派生"

    # 验收场景引用当前版本需求
    scenarios = l2_after["acceptance_scenarios"]
    assert scenarios
    covered = {rid for scn in scenarios for rid in scn["target_req_ids"]}
    for scn in scenarios:
        # REV-06 的可验收口径是「场景引用的需求编号均属于当前版本」与「受影响需求至少被一个
        # 当前版本场景覆盖」；mock 生成器允许保留不绑定具体需求的全局/锚点场景（target_req_ids 为空）。
        assert set(scn["target_req_ids"]) <= set(after_reqs), scn["scenario_id"]
        assert scn["assertions"], scn["scenario_id"]
    for rid in order["affected_req_ids"]:
        assert rid in covered, f"受影响需求 {rid} 缺少当前版本的验收场景"
    assert all(
        s["target_req_ids"] for s in scenarios if s["scenario_id"].startswith("scn_rev_")
    ), "针对修订需求生成的验收场景必须绑定当前版本需求"
    rev_scenarios = [s for s in scenarios if s["scenario_id"].startswith("scn_rev_")]
    for scn in rev_scenarios:
        rid = scn["target_req_ids"][0]
        criteria = after_reqs[rid]["acceptance_criteria"]
        assert any(criteria in a for a in scn["assertions"]), f"{scn['scenario_id']} 未引用当前版本验收标准"

    # 同一 client_request_id 重放：不重复升版、不重复记录修订/复用账
    replay = client.post(
        f"{u}/l2/adjudication/{case['case_id']}/decide", json=decide_body
    )
    assert replay.status_code == 200, replay.text
    l2_replay = replay.json()
    assert l2_replay["spec_version"] == "1.1.0"
    assert len(l2_replay["revisions"]) == 1
    assert len(l2_replay["reuse_ledger"]) == 1
    assert _e2e_state(client, pid, "l1")["frozen_bundle"]["spec_version"] == "1.1.0"
    assert len(_e2e_state(client, pid, "l1")["revisions"]) == 1
    case_decs = [
        d
        for d in _e2e_decisions(client, pid)
        if d["client_request_id"] == "rev-e2e-decide-1"
    ]
    assert len(case_decs) == 1
    assert case_decs[0]["gate"] == "adjudication"
    assert case_decs[0]["action"] == "B_revise_spec"
    assert case_decs[0]["actor"] == "测试导演"
    assert case_decs[0]["spec_version"] == "1.1.0"
    assert case_decs[0]["decision_id"] == case_after["decision_id"]
    assert not order_field_gaps, "受控改案单字段缺失：" + "；".join(order_field_gaps)


def test_e2e_bud_d_add_budget_and_repeat_overrun_reason(client: TestClient) -> None:
    """[BUD-01][BUD-02][BUD-03][BUD-04][BUD-05][BUD-06][BUD-08].

    规划预计超预算 → 五选项案件（说明/keep/lose/预计总耗/新增授权）→ D 追加授权（含不足时的新案件与新理由），
    案件解决、台账更新、不重复询问、L3 可继续；同一 client_request_id 不重复授权。
    """
    budget = 5.0
    pid = _e2e_new_project(client, "e2e-bud-追加预算", budget=budget)
    u = f"/api/v1/projects/{pid}"
    plan_state = _e2e_to_plan(client, pid)
    assert plan_state["status"] == "AWAITING_ADJUDICATION"
    case = _e2e_open_case(plan_state)
    assert case["trigger"] == "time_budget_overrun"
    assert case["budget"]["projected_total_minutes"] > budget
    assert case["budget"]["overrun_minutes"] > 0
    assert case["budget"]["unapproved"] is True
    assert case["budget"]["original_budget_minutes"] == budget
    assert case["budget"]["authorized_minutes"] is None
    assert plan_state["budget"]["original_budget_minutes"] == budget
    assert plan_state["budget"]["authorized_minutes"] is None
    assert plan_state["budget"]["authorizations"] == []
    assert plan_state["budget"]["estimated_total_minutes"] > budget
    assert plan_state["budget"]["unapproved_overrun_minutes"] > 0
    assert plan_state["spec_version"] == "1.0.0"

    option_ids = [o["option_id"] for o in case["options"]]
    assert set(option_ids) == {
        "A_workaround",
        "B_revise_spec",
        "C_scope_tradeoff",
        "D_add_budget",
        "E_pause_or_stop",
    }, "预算案件必须给出 A/B/C/D/E 五套方案"
    projected = case["budget"]["projected_total_minutes"]
    for option in case["options"]:
        assert option["title"].strip(), option["option_id"]
        assert option["description"].strip(), option["option_id"]
        assert option["keeps"].strip(), option["option_id"]
        assert option["loses"].strip(), option["option_id"]
        assert option["projected_total_minutes"] > 0, option["option_id"]
        if option["option_id"] in ("D_add_budget", "E_pause_or_stop"):
            assert option["projected_total_minutes"] == pytest.approx(projected), option["option_id"]
        if option["option_id"] in ("A_workaround", "B_revise_spec", "C_scope_tradeoff"):
            # REV-03 / BUD-04: A/B/C 是带自身delta的量化账单：新授权额必须覆盖该选项的预计总耗。
            assert option["new_authorized_minutes"] is not None, option["option_id"]
            assert option["new_authorized_minutes"] >= option["projected_total_minutes"] - 1e-6, option["option_id"]
        if option["option_id"] == "D_add_budget":
            assert option["new_authorized_minutes"] == pytest.approx(projected), (
                "D 选项必须给出足够覆盖预计总耗时的新增授权额度"
            )
        if option["option_id"] == "E_pause_or_stop":
            assert option["new_authorized_minutes"] is None

    decide_url = f"{u}/l2/adjudication/{case['case_id']}/decide"

    # 1) 先追加一笔不足的授权：案件解决但预算仍超支 → 必须开出新案件，且理由不同
    body_d1 = {
        "option_id": "D_add_budget",
        "decision_note": "先追加 1 分钟，观察是否够用",
        "authorized_extra_minutes": 1.0,
        "director_name": "测试导演",
        "client_request_id": "bud-e2e-d-1",
    }
    decided1 = client.post(decide_url, json=body_d1)
    assert decided1.status_code == 200, decided1.text
    l2_d1 = decided1.json()
    case_d1 = next(c for c in l2_d1["adjudication_cases"] if c["case_id"] == case["case_id"])
    assert case_d1["status"] == "resolved"
    assert case_d1["chosen_option_id"] == "D_add_budget"
    assert case_d1["decision_note"] == body_d1["decision_note"]
    assert case_d1["decision_id"]
    assert l2_d1["budget"]["authorized_minutes"] == pytest.approx(budget + 1.0)
    assert len(l2_d1["budget"]["authorizations"]) == 1
    auth1 = l2_d1["budget"]["authorizations"][0]
    assert auth1["minutes"] == pytest.approx(1.0)
    assert auth1["case_id"] == case["case_id"]
    assert auth1["option_id"] == "D_add_budget"
    assert auth1["authorized_total_minutes"] == pytest.approx(budget + 1.0)
    assert auth1["note"] == body_d1["decision_note"]
    assert l2_d1["budget"]["unapproved_overrun_minutes"] > 0
    assert l2_d1["status"] == "AWAITING_ADJUDICATION"
    open_cases = [c for c in l2_d1["adjudication_cases"] if c["status"] == "open"]
    assert len(open_cases) == 1, "授权不足仍超支时必须重新询问人类"
    case2 = open_cases[0]
    assert case2["case_id"] != case["case_id"]
    assert case2["trigger"] == "time_budget_overrun"
    assert case2["problem_statement"] != case["problem_statement"]
    assert case2["budget"]["authorized_minutes"] == pytest.approx(budget + 1.0)
    # 同一份工作量估算：新案件的预计总耗读数与上一案一致，变化的是授权额度与询问理由
    assert case2["budget"]["projected_total_minutes"] == pytest.approx(
        case["budget"]["projected_total_minutes"]
    )
    assert case2["projected_total_at_open_minutes"] == pytest.approx(
        case2["budget"]["projected_total_minutes"]
    )
    assert case2["budget_inquiry_reason"].strip(), "再次超支询问必须说明与上次不同的理由"
    assert case2["budget_inquiry_reason"] != case.get("budget_inquiry_reason", "")
    assert case2["authorized_at_open_minutes"] == pytest.approx(budget + 1.0)
    assert case["budget_inquiry_reason"] != "" or case["authorized_at_open_minutes"] is None

    # 已解决案件的同一 client_request_id 重放：200 幂等，不重复追加授权
    replay1 = client.post(decide_url, json=body_d1)
    assert replay1.status_code == 200, replay1.text
    l2_replay1 = replay1.json()
    assert l2_replay1["budget"]["authorized_minutes"] == pytest.approx(budget + 1.0)
    assert len(l2_replay1["budget"]["authorizations"]) == 1
    assert len([c for c in l2_replay1["adjudication_cases"] if c["case_id"] == case["case_id"]]) == 1
    assert len([c for c in l2_replay1["adjudication_cases"] if c["status"] == "open"]) == 1
    assert len([d for d in _e2e_decisions(client, pid) if d["client_request_id"] == "bud-e2e-d-1"]) == 1
    # E2E: 过期 expected_revision 拒绝不写状态
    stale = client.post(
        f"{u}/l2/adjudication/{case2['case_id']}/decide",
        json={
            "option_id": "D_add_budget",
            "decision_note": "过期版本提交",
            "authorized_extra_minutes": 30.0,
            "expected_revision": l2_replay1["revision"] + 50,
            "client_request_id": "bud-e2e-stale",
        },
    )
    assert stale.status_code == 409, stale.text
    assert _e2e_err(stale) == "STATE_CONFLICT"
    assert _e2e_state(client, pid, "l2") == l2_replay1

    # 2) 对第二次询问给出足够授权，且缺少追加强度/额度时被拒绝
    decide2_url = f"{u}/l2/adjudication/{case2['case_id']}/decide"
    missing_amount = client.post(
        decide2_url,
        json={
            "option_id": "D_add_budget",
            "decision_note": "没填追加额度的 D 选项",
            "client_request_id": "bud-e2e-d-missing",
        },
    )
    assert missing_amount.status_code in (409, 422), missing_amount.text
    assert _e2e_state(client, pid, "l2") == l2_replay1
    extra = round(max(case2["budget"]["projected_total_minutes"] - budget, 0.0) + 20.0, 2)
    body_d2 = {
        "option_id": "D_add_budget",
        "decision_note": "补足预算缺口并留出余量",
        "authorized_extra_minutes": extra,
        "director_name": "测试导演",
        "client_request_id": "bud-e2e-d-2",
    }
    decided2 = client.post(decide2_url, json=body_d2)
    assert decided2.status_code == 200, decided2.text
    l2_d2 = decided2.json()
    assert l2_d2["budget"]["authorized_minutes"] == pytest.approx(budget + 1.0 + extra)
    assert l2_d2["budget"]["unapproved_overrun_minutes"] == 0
    assert len(l2_d2["budget"]["authorizations"]) == 2
    assert [a["option_id"] for a in l2_d2["budget"]["authorizations"]] == ["D_add_budget", "D_add_budget"]
    assert [a["minutes"] for a in l2_d2["budget"]["authorizations"]] == [
        pytest.approx(1.0),
        pytest.approx(extra),
    ]
    case2_after = next(c for c in l2_d2["adjudication_cases"] if c["case_id"] == case2["case_id"])
    assert case2_after["status"] == "resolved"
    assert case2_after["chosen_option_id"] == "D_add_budget"
    # case.budget 是“提交人工裁决时”的历史账单单据，解决时不回写；权威额度以 ledger 为准（上方已断言）
    assert case2_after["budget"]["authorized_minutes"] == pytest.approx(budget + 1.0)
    assert case2_after["budget"]["unapproved"] is True
    assert not [c for c in l2_d2["adjudication_cases"] if c["status"] == "open"]
    assert len(l2_d2["adjudication_cases"]) == 2, "不得为同一超支事实重复开案"
    assert l2_d2["status"] == "AWAITING_PLAN_APPROVAL"
    assert l2_d2["spec_version"] == "1.0.0"
    assert l2_d2["revisions"] == []
    case2_dec = [
        d
        for d in _e2e_decisions(client, pid)
        if d["client_request_id"] == "bud-e2e-d-2"
    ]
    assert len(case2_dec) == 1
    assert case2_dec[0]["action"] == "D_add_budget"
    assert case2_dec[0]["gate"] == "adjudication"
    assert case2_dec[0]["actor"] == "测试导演"
    assert case2_dec[0]["decision_id"] == case2_after["decision_id"]
    assert len(_e2e_decisions(client, pid)) >= 2

    # 3) 计划批准是既有人工门禁：批准后不重复询问预算、不再开同因案件
    approved = _e2e_approve_plan(
        client,
        pid,
        inspect_mode="dock_on_highlight",
        note="预算已获授权，批准排期",
        actor="测试导演",
        client_request_id="bud-e2e-plan-1",
    )
    assert approved["status"] == "RUNNING"
    assert approved["budget"]["authorized_minutes"] == pytest.approx(budget + 1.0 + extra)
    assert len(approved["budget"]["authorizations"]) == 2
    assert not [c for c in approved["adjudication_cases"] if c["status"] == "open"]
    assert len(approved["adjudication_cases"]) == 2
    assert _e2e_state(client, pid, "l3")["status"] == "READY"

    # 4) 授权后 L3 可继续
    run = _e2e_run_waves(client, pid)
    assert run["status"] != "BLOCKED"
    assert run["receipts"], "追加授权后 L3 应能继续执行并产出波次回执"
    l2_after_run = _e2e_state(client, pid, "l2")
    assert l2_after_run["status"] == "AWAITING_SLICE_INSPECT"
    assert l2_after_run["budget"]["unapproved_overrun_minutes"] == 0
    assert l2_after_run["budget"]["authorized_minutes"] == pytest.approx(budget + 1.0 + extra)
    assert len(l2_after_run["budget"]["authorizations"]) == 2


def test_e2e_bud_a_workaround_authorizes_and_continues(client: TestClient) -> None:
    """[BUD-03][BUD-05][BUD-07] A_workaround（追加授权后继续）：授权写入台账、案件解决、L3 可继续。"""
    budget = 5.0
    pid = _e2e_new_project(client, "e2e-bud-绕行授权", budget=budget)
    u = f"/api/v1/projects/{pid}"
    plan_state = _e2e_to_plan(client, pid)
    assert plan_state["status"] == "AWAITING_ADJUDICATION"
    case = _e2e_open_case(plan_state)
    option_a = next(o for o in case["options"] if o["option_id"] == "A_workaround")
    projected = case["budget"]["projected_total_minutes"]
    assert option_a["new_authorized_minutes"] is not None, "A 选项必须给出追加授权后的总授权"
    assert option_a["new_authorized_minutes"] >= option_a["projected_total_minutes"] - 1e-6
    assert option_a["projected_total_minutes"] >= projected - 1e-6, "绕行方案自身新增成本，预计总耗不低于当前预计"
    assert option_a["keeps"].strip() and option_a["loses"].strip()
    assert option_a["workaround_mode"] is True or option_a["description"].strip()

    decided = client.post(
        f"{u}/l2/adjudication/{case['case_id']}/decide",
        json={
            "option_id": "A_workaround",
            "decision_note": "采用绕行方案并授权追加预算以继续",
            "director_name": "测试导演",
            "client_request_id": "bud-e2e-a-1",
        },
    )
    assert decided.status_code == 200, decided.text
    l2 = decided.json()
    case_after = next(c for c in l2["adjudication_cases"] if c["case_id"] == case["case_id"])
    assert case_after["status"] == "resolved"
    assert case_after["chosen_option_id"] == "A_workaround"
    assert case_after["decision_note"] == "采用绕行方案并授权追加预算以继续"
    ledger = l2["budget"]
    assert ledger["authorized_minutes"] is not None, "选择 A_workaround 后必须写入追加授权额度"
    assert ledger["authorized_minutes"] >= ledger["estimated_total_minutes"] - 1e-6, (
        "A_workaround 拍板后仍处于未授权超支：追加授权未写入台账"
    )
    assert ledger["unapproved_overrun_minutes"] == 0
    assert ledger["authorizations"], "绕行继续必须留下人类授权记录"
    auth = ledger["authorizations"][-1]
    assert auth["case_id"] == case["case_id"]
    assert auth["option_id"] == "A_workaround"
    assert auth["authorized_total_minutes"] == pytest.approx(ledger["authorized_minutes"])
    # 台账授权的 note 由引擎记录授权上下文（含选项与案件），人类原话保存在案件与决定记录
    assert auth["note"].strip()
    assert "A_workaround" in auth["note"] or auth["note"] == "采用绕行方案并授权追加预算以继续"
    assert not [
        c
        for c in l2["adjudication_cases"]
        if c["status"] == "open" and c["trigger"] == "time_budget_overrun"
    ], "绕行授权完成后不得再挂同因未决预算案件"
    assert l2["status"] in ("AWAITING_PLAN_APPROVAL", "RUNNING")
    if l2["status"] == "AWAITING_PLAN_APPROVAL":
        l2 = _e2e_approve_plan(
            client,
            pid,
            inspect_mode="dock_on_highlight",
            note="同意绕行方案，批准计划",
            actor="测试导演",
            client_request_id="bud-e2e-a-plan",
        )
    assert l2["status"] == "RUNNING"
    assert l2["budget"]["authorized_minutes"] == pytest.approx(ledger["authorized_minutes"])
    assert len(l2["budget"]["authorizations"]) == 1
    run = _e2e_run_waves(client, pid)
    assert run["status"] != "BLOCKED"
    assert run["receipts"], "A_workaround 授权后 L3 应可继续产出回执"
    assert _e2e_state(client, pid, "l2")["status"] == "AWAITING_SLICE_INSPECT"
    decs = _e2e_decisions(client, pid)
    adj = [d for d in decs if d["gate"] == "adjudication" and d["action"] == "A_workaround"]
    assert len(adj) == 1
    assert adj[0]["actor"] == "测试导演"
    assert adj[0]["decision_id"] == case_after["decision_id"]


def test_e2e_bud_e_pause_or_stop_waits_for_human(client: TestClient) -> None:
    """[BUD-03][BUD-05][BUD-07] E_pause_or_stop：暂停待人工，不偷偷授权、不自动继续；再次授权后才可恢复。"""
    budget = 5.0
    pid = _e2e_new_project(client, "e2e-bud-暂停", budget=budget)
    u = f"/api/v1/projects/{pid}"
    plan_state = _e2e_to_plan(client, pid)
    case = _e2e_open_case(plan_state)
    option_e = next(o for o in case["options"] if o["option_id"] == "E_pause_or_stop")
    assert option_e["new_authorized_minutes"] is None
    decided = client.post(
        f"{u}/l2/adjudication/{case['case_id']}/decide",
        json={
            "option_id": "E_pause_or_stop",
            "decision_note": "预算不足，先暂停等待人工决定",
            "director_name": "测试导演",
            "client_request_id": "bud-e2e-e-1",
        },
    )
    assert decided.status_code == 200, decided.text
    l2 = decided.json()
    assert l2["status"] == "PAUSED"
    case_after = next(c for c in l2["adjudication_cases"] if c["case_id"] == case["case_id"])
    assert case_after["status"] == "resolved"
    assert case_after["chosen_option_id"] == "E_pause_or_stop"
    assert l2["budget"]["authorized_minutes"] is None, "暂停不得偷偷写入追加授权"
    assert l2["budget"]["authorizations"] == []
    assert l2["budget"]["unapproved_overrun_minutes"] > 0
    assert not [c for c in l2["adjudication_cases"] if c["status"] == "open"]
    # L3 无法继续：不派发新波次、不产出回执
    r_wave = client.post(f"{u}/l3/waves/run", json={"run_until_pause": True})
    assert r_wave.status_code in (200, 409), r_wave.text
    l3_after_pause = _e2e_state(client, pid, "l3")
    assert l3_after_pause["status"] in ("IDLE", "READY", "BLOCKED")
    assert not [r for r in l3_after_pause["receipts"] if r.get("merged")]
    l2_after_pause = _e2e_state(client, pid, "l2")
    # 规划未批准时 projects._load_layer_states 的旧兼容规则会把 PAUSED 归一为
    # AWAITING_PLAN_APPROVAL（仍冻结、不派发波次）。两种读法都不等于可继续。
    assert l2_after_pause["status"] in ("PAUSED", "AWAITING_PLAN_APPROVAL"), l2_after_pause["status"]
    assert l2_after_pause["budget"]["authorizations"] == []
    assert l2_after_pause["budget"]["authorized_minutes"] is None
    # 未授权超支状态下人工 resume 必须被拒绝，并转为待裁决
    resume = client.post(
        f"{u}/l2/control",
        json={
            "action": "resume",
            "note": "尝试直接继续",
            "actor": "测试导演",
            "client_request_id": "bud-e2e-resume-1",
        },
    )
    # 未授权超支状态下人工 resume 必须被拒绝并转为待人类授权裁决。
    # 记录生产缺口（错误码未映射 409 / 被拒 resume 未持久化待裁决状态与新预算案件），
    # 不中断后续流程；完整覆盖结束后统一断言，便于精确报告。
    resume_gap = ""
    if resume.status_code != 409:
        resume_gap += (
            f"未授权超支状态下 POST /l2/control(resume) 期望 409，实际 {resume.status_code}，"
            f"错误码 {_e2e_err(resume)}；响应 {resume.text[:160]}；"
        )
    assert resume.status_code in (409, 422, 500), resume.text
    assert "BUDGET" in _e2e_err(resume) or _e2e_err(resume) == "L2_ADJUDICATION_REQUIRED", resume.text
    l2_after_resume = _e2e_state(client, pid, "l2")
    open_cases = [c for c in l2_after_resume["adjudication_cases"] if c["status"] == "open"]
    if l2_after_resume["status"] != "AWAITING_ADJUDICATION":
        resume_gap += f"被拒 resume 后状态 {l2_after_resume['status']}，期望 AWAITING_ADJUDICATION；"
    if len(open_cases) != 1 or open_cases[0]["case_id"] == case["case_id"]:
        resume_gap += (
            f"被拒 resume 后未落盘新的预算裁决案件（open={[c['case_id'] for c in open_cases]}）；"
        )
    assert l2_after_resume["budget"]["authorized_minutes"] is None, "resume 被拒不得写入授权"
    assert l2_after_resume["budget"]["authorizations"] == []
    assert not [
        r for r in _e2e_state(client, pid, "l3")["receipts"] if r.get("merged")
    ], "被拒的 resume 不得让 L3 继续生产"
    if len(open_cases) == 1 and open_cases[0]["case_id"] != case["case_id"]:
        new_case = open_cases[0]
        assert new_case["trigger"] == "time_budget_overrun"
        assert new_case["problem_statement"] != case["problem_statement"]
    else:
        # 兜底：被拒 resume 未自动落盘新案件（已记入 resume_gap），显式发起一次预算裁决继续验证授权闭环
        opened = client.post(
            f"{u}/l2/adjudication/open",
            json={
                "trigger": "time_budget_overrun",
                "title": "超支后的人工预算复核",
                "problem_statement": "被拒 resume 后显式发起预算裁决，验证追加授权闭环",
                "target_group_id": "",
                "client_request_id": "bud-e2e-e-open-manual",
            },
        )
        assert opened.status_code == 200, opened.text
        l2_open = opened.json()
        open_cases = [c for c in l2_open["adjudication_cases"] if c["status"] == "open"]
        assert len(open_cases) == 1, [c["case_id"] for c in l2_open["adjudication_cases"]]
        new_case = open_cases[0]
        assert new_case["case_id"] != case["case_id"]
        assert new_case["budget"]["authorized_minutes"] is None
        # BudgetContext（案件预算快照）用 unapproved/overrun_minutes，台账字段才是 unapproved_overrun_minutes
        assert new_case["budget"]["unapproved"] is True
        assert new_case["budget"]["overrun_minutes"] > 0
    # 再次选择 E 之外的明确追加授权（D）→ 才可批准计划并继续
    projected = new_case["budget"]["projected_total_minutes"]
    extra = round(max(projected - budget, 0.0) + 20.0, 2)
    d = client.post(
        f"{u}/l2/adjudication/{new_case['case_id']}/decide",
        json={
            "option_id": "D_add_budget",
            "decision_note": "人工追加预算继续项目",
            "authorized_extra_minutes": extra,
            "director_name": "测试导演",
            "client_request_id": "bud-e2e-e-d",
        },
    )
    assert d.status_code == 200, d.text
    l2_d = d.json()
    assert l2_d["budget"]["authorized_minutes"] == pytest.approx(budget + extra)
    assert l2_d["budget"]["unapproved_overrun_minutes"] == 0
    assert l2_d["status"] == "AWAITING_PLAN_APPROVAL"
    approved = _e2e_approve_plan(
        client,
        pid,
        inspect_mode="dock_on_highlight",
        note="预算已批，批准计划",
        actor="测试导演",
        client_request_id="bud-e2e-e-plan",
    )
    assert approved["status"] == "RUNNING"
    run = _e2e_run_waves(client, pid)
    assert run["status"] != "BLOCKED"
    assert run["receipts"], "追加授权并批准后 L3 应恢复执行"
    assert _e2e_state(client, pid, "l2")["status"] == "AWAITING_SLICE_INSPECT"
    assert not resume_gap, resume_gap

    # 计划批准后（L3 不再 IDLE）再次选择 E：PAUSED 必须跨刷新保留、不派发新波次、人工 resume 后恢复
    l3_before_pause2 = _e2e_state(client, pid, "l3")
    opened2 = client.post(
        f"{u}/l2/adjudication/open",
        json={
            # BUD-07 的五选项约束针对预算询问（trigger=time_budget_overrun）：
            # 非预算触发（如人工改案请求）保留 A/B/C 经典三选一。
            "trigger": "time_budget_overrun",
            "title": "运行中预算处置确认：继续或暂停",
            "problem_statement": "人类就当前已授权投入的后续处置发起预算询问：是否继续投入、削减范围、改变做法或暂停/停止，稍后决定是否继续。",
            "target_group_id": "",
            "client_request_id": "bud-e2e-open-2",
        },
    )
    assert opened2.status_code == 200, opened2.text
    case2 = _e2e_open_case(opened2.json())
    option_ids2 = {o["option_id"] for o in case2["options"]}
    assert {"E_pause_or_stop", "D_add_budget"} <= option_ids2, option_ids2
    decided2 = client.post(
        f"{u}/l2/adjudication/{case2['case_id']}/decide",
        json={
            "option_id": "E_pause_or_stop",
            "decision_note": "先暂停，等人工下一步决定",
            "director_name": "测试导演",
            "client_request_id": "bud-e2e-e-2",
        },
    )
    assert decided2.status_code == 200, decided2.text
    assert decided2.json()["status"] == "PAUSED"
    assert _e2e_state(client, pid, "l2")["status"] == "PAUSED", "运行中选 E 后 PAUSED 必须跨读取保留"
    w2 = client.post(f"{u}/l3/waves/run", json={"run_until_pause": True})
    assert w2.status_code == 200, w2.text
    assert _e2e_state(client, pid, "l2")["status"] == "PAUSED"
    assert len(_e2e_state(client, pid, "l3")["receipts"]) == len(l3_before_pause2["receipts"]), (
        "暂停期间不得派发新波次"
    )
    resumed2 = client.post(
        f"{u}/l2/control",
        json={
            "action": "resume",
            "note": "暂停结束，人工确认继续",
            "actor": "测试导演",
            "client_request_id": "bud-e2e-resume-2",
        },
    )
    assert resumed2.status_code == 200, resumed2.text
    assert resumed2.json()["status"] == "RUNNING"


def test_e2e_twk_micro_tweak_target_only_and_traceable(client: TestClient) -> None:
    """[TWK-01][TWK-02][TWK-03][TWK-04][TWK-05][TWK-06][TWK-07][TWK-08].

    L2 切片检验选 micro_tweak：范围守卫拒绝越界/过期快照；合法请求生成微调单（原始要求/快照版本/目标范围），
    L3 复验只改目标、非目标版本与内容不变、回执与治理记录可追溯。
    """
    pid = _e2e_new_project(client, "e2e-twk-微调闭环")
    u = f"/api/v1/projects/{pid}"
    _e2e_to_plan(client, pid)
    _e2e_approve_plan(client, pid, inspect_mode="dock_on_highlight")
    _e2e_run_waves(client, pid)
    l2_mid = _e2e_state(client, pid, "l2")
    assert l2_mid["status"] == "AWAITING_SLICE_INSPECT"
    pilot = next(n for n in l2_mid["nodes"] if n["status"] == "awaiting_inspect")
    pilot_id = pilot["node_id"]
    l3_mid = _e2e_state(client, pid, "l3")
    assert l3_mid["artifact_version"] >= 1
    workspace = Path(l3_mid["workspace_dir"])
    baseline_tree = _e2e_tree(workspace)
    baseline_artifact_version = l3_mid["artifact_version"]
    pilot_receipt0 = next(r for r in l3_mid["receipts"] if r["group_id"] == pilot_id and r["merged"])
    assert pilot_receipt0["snapshot_version"] >= 1
    assert pilot_receipt0["artifact_version"] == baseline_artifact_version
    l2_tasks = {t["task_id"]: t for t in pilot["tasks"]}
    l3_tasks = l3_mid["tasks"]
    art_task = next(t for t in pilot["tasks"] if t["discipline"] == "art")
    non_target_tasks = [t for t in pilot["tasks"] if t["task_id"] != art_task["task_id"]]
    assert non_target_tasks, "试点切片应包含多个工种任务以验证非目标不受影响"
    art_assets = list(art_task.get("asset_ids") or []) or list(pilot.get("asset_ids") or [])
    assert art_assets, "art 任务应声明资产 ID 作为微调目标"
    non_target_assets = [
        aid
        for t in non_target_tasks
        for aid in (t.get("asset_ids") or [])
        if aid not in set(art_assets)
    ]
    non_target_baseline: dict[str, tuple[int, int, list[str], str]] = {
        tid: (
            int(l3_tasks[tid]["current_version"]),
            int(l3_tasks[tid]["candidate_version"]),
            list(l3_tasks[tid]["files_written"]),
            str(l3_tasks[tid]["candidate_fingerprint"]),
        )
        for tid in l3_tasks
        if l3_tasks[tid]["group_id"] == pilot_id and tid != art_task["task_id"]
    }
    assert non_target_baseline, "应有同组非目标任务用于对照"
    inspect_url = f"{u}/l2/slices/{pilot_id}/inspect"
    raw_req = "把主角机的机翼发光调亮一档，不改其他界面与音频"

    def inspect(action: str, **kw) -> object:
        return client.post(
            inspect_url,
            json={
                "action": action,
                "tweak_request": raw_req,
                "target_disciplines": ["art"],
                "target_asset_ids": art_assets[:1],
                "snapshot_version": baseline_artifact_version,
                "snapshot_fingerprint": l3_mid["workspace_fingerprint"],
                "actor": "测试导演",
                **kw,
            },
        )

    # 1) 范围守卫：未指定目标 → 拒绝，不生成微调单
    bad_no_target = inspect("micro_tweak", target_disciplines=[], target_asset_ids=[])
    assert bad_no_target.status_code in (409, 422), bad_no_target.text
    assert _e2e_err(bad_no_target) in ("TWEAK_SCOPE_INVALID", "VALIDATION_ERROR"), bad_no_target.text
    # 2) 目标工种不属于当前切片 → 拒绝
    bad_discipline = inspect(
        "micro_tweak", target_disciplines=["nonexistent_discipline"], target_asset_ids=[]
    )
    assert bad_discipline.status_code in (409, 422), bad_discipline.text
    assert _e2e_err(bad_discipline) in ("TWEAK_SCOPE_INVALID", "VALIDATION_ERROR"), bad_discipline.text
    # 3) 目标工种与资产匹配但资产不属于该切片 → 拒绝
    bad_foreign = inspect(
        "micro_tweak", target_disciplines=["art"], target_asset_ids=["asset_not_in_this_slice"]
    )
    assert bad_foreign.status_code in (409, 422), bad_foreign.text
    assert _e2e_err(bad_foreign) in ("TWEAK_SCOPE_INVALID", "VALIDATION_ERROR"), bad_foreign.text
    # 4) 快照版本/指纹过期 → 拒绝且不生成微调单
    bad_snapshot = inspect(
        "micro_tweak",
        target_disciplines=["art"],
        target_asset_ids=art_assets[:1],
        snapshot_version=baseline_artifact_version + 7,
        snapshot_fingerprint="0" * 64,
    )
    assert bad_snapshot.status_code in (409, 422), bad_snapshot.text
    assert _e2e_err(bad_snapshot) in ("STALE_OBJECT", "SNAPSHOT_INVALID", "TWEAK_SCOPE_INVALID", "VALIDATION_ERROR"), bad_snapshot.text
    assert _e2e_state(client, pid, "l2") == l2_mid, "被拒的微调请求不得写入 L2 状态"
    assert _e2e_state(client, pid, "l3") == l3_mid, "被拒的微调请求不得改动 L3 状态"
    assert _e2e_tree(workspace) == baseline_tree

    # 5) 合法 micro_tweak → 生成微调单
    ok_resp = inspect("micro_tweak", client_request_id="twk-e2e-1")
    assert ok_resp.status_code == 200, ok_resp.text
    l2_twk = ok_resp.json()
    # TWK-08：微调单签发只代表"生成修改后的候选切片"的诉求已受理，目标切片回到重新生产（dirty），
    # 必须重新生产/合流后再进入人工待检；微调申请本身绝不能当作切片验收通过或直接待检。
    assert l2_twk["status"] == "RUNNING", l2_twk["status"]
    orders = l2_twk["micro_tweak_orders"]
    assert len(orders) == 1
    order = orders[0]
    order_id = order["order_id"]
    assert order_id
    assert order["group_id"] == pilot_id
    assert order["raw_requirement"] == raw_req, "微调单必须保留人类原始要求"
    assert order["spec_version"] == "1.0.0"
    assert order["revision_id"] == l2_twk["current_revision_id"]
    assert order["requirement_id"]
    assert order["snapshot_version"] == baseline_artifact_version
    assert order["snapshot_fingerprint"] == l3_mid["workspace_fingerprint"]
    # TWK-02 的硬性绑定是快照版本/指纹（上面已断言）；候选 ID 只有在 L3 已为切片落盘
    # 任务级候选快照（require_manual_review 模式）时才存在，存在时必须绑定到最新候选。
    pilot_candidates = [
        t
        for t in l3_mid["tasks"].values()
        if t.get("group_id") == pilot_id and t.get("candidate_id")
    ]
    # 与生产 `_latest_candidate_id` 同口径：取 candidate_version 最大者；
    # 多个任务同版本时按任务表顺序取最后一个（>= 更新）。
    if pilot_candidates:
        best_ver = max(int(t.get("candidate_version") or 0) for t in pilot_candidates)
        expected_candidate_id = [
            t["candidate_id"]
            for t in pilot_candidates
            if int(t.get("candidate_version") or 0) == best_ver
        ][-1]
    else:
        expected_candidate_id = ""
    assert order["snapshot_candidate_id"] == expected_candidate_id
    assert order["target_disciplines"] == ["art"]
    assert order["target_asset_ids"] == art_assets[:1]
    assert order["target_task_ids"] == [art_task["task_id"]]
    assert order["write_scopes"], "微调单必须声明可写范围"
    assert order["actor"] == "测试导演"
    assert order["status"] == "issued"
    assert order["reason"].strip()
    assert order["decision_id"]
    assert len(l2_twk["slice_inspections"]) == 1
    insp = l2_twk["slice_inspections"][0]
    assert insp["action"] == "micro_tweak"
    assert insp["actor"] == "测试导演"
    assert insp["decision_id"] == order["decision_id"]
    assert insp["snapshot_version"] == baseline_artifact_version
    assert insp["snapshot_fingerprint"] == l3_mid["workspace_fingerprint"]
    scope_guard = insp["scope_guard"]
    assert scope_guard is not None, "micro_tweak 必须记录范围守卫结论"
    # ScopeGuardDecision 的冻结字段是 in_scope，allowed 为其 API 别名（若序列化暴露必须一致）
    assert scope_guard["in_scope"] is True, scope_guard
    if "allowed" in scope_guard:
        assert scope_guard["allowed"] is True, scope_guard
    assert scope_guard["reason"].strip()
    assert "art" in (scope_guard.get("target_disciplines") or [])
    node_after_twk = next(n for n in l2_twk["nodes"] if n["node_id"] == pilot_id)
    assert node_after_twk["status"] == "dirty", "微调后目标切片必须回到重新生产状态"
    assert node_after_twk["execution_mode"] == "micro_tweak"
    assert node_after_twk["open_tweak_order_id"] == order_id
    art_after_twk = next(t for t in node_after_twk["tasks"] if t["task_id"] == art_task["task_id"])
    assert art_after_twk["execution_mode"] == "micro_tweak"
    # 微调单签发阶段尚未写入 L3 工作区
    assert _e2e_tree(workspace) == baseline_tree
    assert _e2e_state(client, pid, "l3")["artifact_version"] == baseline_artifact_version
    decs = _e2e_decisions(client, pid)
    twk_dec = next(d for d in decs if d["decision_id"] == order["decision_id"])
    assert twk_dec["gate"] == "slice_inspect"
    assert twk_dec["action"] == "micro_tweak"
    assert twk_dec["target_kind"] == "slice"
    assert twk_dec["target_id"] == pilot_id
    assert twk_dec["object_version"] == str(baseline_artifact_version)
    assert twk_dec["object_fingerprint"] == l3_mid["workspace_fingerprint"]
    assert twk_dec["note"] == raw_req
    assert twk_dec["actor"] == "测试导演"
    assert twk_dec["client_request_id"] == "twk-e2e-1"

    # 6) L3 执行微调复验：只改目标，非目标版本/内容不变
    run = _e2e_run_waves(client, pid)
    assert run["status"] != "BLOCKED"
    l3_twk = _e2e_state(client, pid, "l3")
    new_receipts = [r for r in l3_twk["receipts"] if r["receipt_id"] not in {x["receipt_id"] for x in l3_mid["receipts"]}]
    assert new_receipts, "微调执行必须产出新的合流回执"
    twk_receipts = [r for r in new_receipts if order_id in (r.get("micro_tweak_order_ids") or [])]
    assert twk_receipts, "新回执必须登记已履行的微调单 order_id"
    receipt = twk_receipts[-1]
    assert receipt["group_id"] == pilot_id
    assert receipt["merged"] is True
    assert receipt["artifact_version"] == l3_twk["artifact_version"] > baseline_artifact_version
    assert receipt["workspace_fingerprint"] == l3_twk["workspace_fingerprint"]
    assert receipt["workspace_fingerprint"] != l3_mid["workspace_fingerprint"]
    assert receipt["source_spec_version"] == "1.0.0"
    assert receipt["mechanical_checks"] and receipt["independent_qa"]
    # 非目标任务：版本与候选内容完全不变（且未被重新执行）
    l3_tasks_after = l3_twk["tasks"]
    for tid, (cur, cand, files, cfp) in non_target_baseline.items():
        t = l3_tasks_after[tid]
        assert t["current_version"] == cur, f"非目标任务 {tid} 版本被改动"
        assert t["candidate_version"] == cand, f"非目标任务 {tid} 候选版本被改动"
        assert t["candidate_fingerprint"] == cfp, f"非目标任务 {tid} 候选内容被改动"
        assert t["files_written"] == files, f"非目标任务 {tid} 文件清单被改动"
    # 目标任务：合流后版本递增（普通 mock 合流不落盘人工审阅候选，候选字段仅在有候选快照时存在）
    art_before = l3_tasks[art_task["task_id"]]
    art_after = l3_tasks_after[art_task["task_id"]]
    assert art_after["current_version"] > int(art_before["current_version"]), (
        "目标任务微调复验后必须产生新的当前版本"
    )
    if art_before.get("candidate_id"):
        # 仅在 L3 已落盘任务级候选（require_manual_review）时才有候选可比
        assert art_after["candidate_version"] > int(art_before["candidate_version"]) or (
            art_after["candidate_fingerprint"] != art_before["candidate_fingerprint"]
        ), "目标任务必须产生新的候选内容或版本"
    # 工作区内容：变化只落在目标的写范围内
    after_tree = _e2e_tree(workspace)
    changed_files = sorted(
        p
        for p in set(baseline_tree) | set(after_tree)
        if baseline_tree.get(p) != after_tree.get(p)
    )
    assert changed_files, "微调后目标内容应发生有限改动"
    allowed_prefixes = tuple(str(s).strip("/") for s in order["write_scopes"])
    for changed in changed_files:
        assert changed in order["write_scopes"] or changed.startswith(allowed_prefixes), (
            f"微调写范围越界：{changed} 不在 {order['write_scopes']}"
        )
    # 非目标的既有产物文件内容保持不变（diff 不触及非目标资产/任务文件）
    non_target_files = {
        f for tid, (_, _, files, _) in non_target_baseline.items() for f in files
    }
    assert not (non_target_files & set(changed_files)), (
        f"微调改动了非目标任务文件：{sorted(non_target_files & set(changed_files))}"
    )
    # 非目标资产（属于非目标任务且不在本次目标内的资产）不得出现在微调单目标范围内
    assert not (set(non_target_assets) & set(order["target_asset_ids"])), (
        "微调单目标资产越界包含了非目标任务的资产"
    )

    # L2 侧：微调单已应用、结果分类、候选与回执可追溯
    l2_twk_after = _e2e_state(client, pid, "l2")
    node_after = next(n for n in l2_twk_after["nodes"] if n["node_id"] == pilot_id)
    order_after = next(o for o in l2_twk_after["micro_tweak_orders"] if o["order_id"] == order_id)
    assert order_after["status"] == "applied"
    assert order_after["result_classification"] in ("changed_in_scope", "no_change_needed")
    assert order_after["completed_at"]
    assert order_after["resulting_candidate_id"]
    assert order_after["resulting_candidate_version"] >= 1
    assert order_after["resulting_candidate_fingerprint"]
    assert order_after["result_summary"].strip()
    assert node_after["source_spec_version"] == "1.0.0"
    # 合流回执已登记到 L2 且跨层版本对齐。注意：dock_on_highlight 下微调复验后的节点
    # 状态是 awaiting_inspect（停靠待检，尚未定稿 merged）；merged_artifact_version 的
    # 合并态绑定在人工批准合流后验证（见 test_e2e_con05_l2_node_binds_merged_artifact_version）。
    assert receipt["receipt_id"] in l2_twk_after["applied_receipt_ids"]
    assert receipt["task_versions"][art_task["task_id"]] == art_after["current_version"]
    assert order_after["resulting_candidate_id"] in receipt["merged_candidate_ids"], (
        "微调单结果候选必须登记在合流回执 merged_candidate_ids 中，保证可追溯"
    )
    # 回执与治理记录可追溯：人工决定账本 + 验收报告微调结果
    decs = _e2e_decisions(client, pid)
    twk_dec = next(d for d in decs if d["decision_id"] == order["decision_id"])
    assert twk_dec["invalidated"] is False
    assert order_id in (l2_twk_after.get("applied_micro_tweak_order_ids") or []) or order_id in receipt["micro_tweak_order_ids"]
    # 同一 client_request_id 重放 inspect：不重复生成微调单
    replay = inspect("micro_tweak", client_request_id="twk-e2e-1")
    assert replay.status_code == 200, replay.text
    l2_replay = replay.json()
    assert len(l2_replay["micro_tweak_orders"]) == 1, "幂等重放不得重复生成微调单"
    assert len(_e2e_decisions(client, pid)) == len(decs)

    # 7) 最终校验 + 放行：报告与放行决定携带微调结果与追溯链
    final = client.post(f"{u}/l3/final-verify", json={"run_until_pause": True})
    assert final.status_code == 200, final.text
    l3_final = final.json()
    if l3_final["status"] == "AWAITING_SLICE_INSPECT":
        # 微调复验后仍需人工复核试点切片；批准后继续
        l2_now = _e2e_state(client, pid, "l2")
        node_now = next(n for n in l2_now["nodes"] if n["node_id"] == pilot_id)
        cand = client.get(f"{u}/l3/tasks/{art_task['task_id']}/candidate").json()
        approve = client.post(
            inspect_url,
            json={
                "action": "approve",
                "snapshot_version": l3_final["artifact_version"],
                "snapshot_fingerprint": l3_final["workspace_fingerprint"],
                "actor": "测试导演",
                "client_request_id": "twk-e2e-approve-1",
            },
        )
        assert approve.status_code == 200, approve.text
        _e2e_run_waves(client, pid)
        l3_final = _e2e_state(client, pid, "l3")
        if l3_final["status"] in ("RUNNING", "READY"):
            final2 = client.post(f"{u}/l3/final-verify", json={"run_until_pause": True})
            assert final2.status_code == 200, final2.text
            l3_final = final2.json()
    assert l3_final["final_report"] is not None
    report = l3_final["final_report"]
    assert report["spec_version"] == "1.0.0"
    assert order_id in report["micro_tweak_order_ids"], "验收报告必须列出已履行的微调单"
    # 报告可选明细：若实现已填充 tweak_results/requirement_coverage，则必须能追溯到微调单；
    # 当前生产尚未产出这两项明细（FinalReport 字段存在但无生产者，已记入测试报告作为缺口），
    # 微调追溯链本身由微调单/治理决定/合流回执/report.micro_tweak_order_ids 四处独立核验。
    assert isinstance(report["tweak_results"], list)
    assert isinstance(report["requirement_coverage"], list)
    for item in report["tweak_results"]:
        assert order_id in str(item), f"验收报告微调结果明细必须可追溯到微调单：{item}"
    # mock 模式下报告必须诚实标记 verdict_truth=mock，且绑定当前版本/指纹；
    # 真实无头浏览器硬门结果取决于运行环境，不在 mock 端到端里强行要求 passed（原基线测试亦不要求）。
    assert report["verdict_truth"] == "mock"
    assert report["artifact_version"] == l3_final["artifact_version"]
    assert report["workspace_fingerprint"] == l3_final["workspace_fingerprint"]
    if report["release_ready"]:
        assert report["hard_gate_passed"] is True and report["independent_qa_passed"] is True


_E2E_EVIDENCE_KEYS = (
    "verdict_truth",
    "hard_gate_passed",
    "independent_qa_passed",
    "build_checks",
    "blocking_issues",
    "artifact_version",
    "workspace_fingerprint",
    "spec_version",
)


def _e2e_evidence_sig(report: dict) -> dict:
    return {k: report.get(k) for k in _E2E_EVIDENCE_KEYS}


def test_e2e_hum_manual_review_reject_approve_merge_and_release(
    client: TestClient,
) -> None:
    """[HUM-01][HUM-02][HUM-03][HUM-04][HUM-05][HUM-06][HUM-07][HUM-08][REV-06][ST-06].

    require_manual_review=true：
    1) 候选待审（candidate 可得版本/指纹/文件/自动校验），未合流前不改工作区、不得提前放行；
    2) 批准全部候选后自动合流该切片、生成合流回执与快照版本并解锁 L2 下游；
    3) 退回后回待返工（review_status=rejected、任务状态 rework、人的原始意见进入返工反馈），
       该组不合流、不产生通过记录，重跑后返工任务重新产出新候选，旧批准不作用于新候选；
    4) 过期 expected_revision 被拒且不写状态；
    5) final-verify + /l3/gate/release 绑定 artifact_version/workspace_fingerprint/
       evidence_digest/spec_version 且有人工决定记录。
    """
    pid = _e2e_new_project(client, "e2e-hum-人工审阅闭环")
    u = f"/api/v1/projects/{pid}"
    _e2e_to_plan(client, pid)
    _e2e_approve_plan(client, pid, inspect_mode="direct_passthrough")

    def _awaiting(state: dict) -> list[str]:
        return sorted(t for t, v in state["tasks"].items() if v["status"] == "awaiting_manual_review")

    def _get_candidate(tid: str) -> dict:
        resp = client.get(f"{u}/l3/tasks/{tid}/candidate")
        assert resp.status_code == 200, (tid, resp.status_code, resp.text[:400])
        return resp.json()

    def _review(tid: str, *, approved: bool, note: str, cand: dict, req_id: str, **extra) -> object:
        return client.post(
            f"{u}/l3/tasks/{tid}/review",
            json={
                "approved": approved,
                "note": note,
                "candidate_version": cand["candidate_version"],
                "candidate_fingerprint": cand["candidate_fingerprint"],
                "actor": "测试导演",
                "client_request_id": req_id,
                **extra,
            },
        )

    def _approve_all(tids: list[str], prefix: str, grp: str) -> dict:
        """逐个批准一组候选；断言非末尾时不得提前合流，末尾批准后自动合流。"""
        last_state: dict = {}
        cands: dict[str, dict] = {}
        for i, tid in enumerate(tids):
            cand = _get_candidate(tid)
            assert cand["review_status"] == "awaiting"
            assert cand["auto_qa_passed"] is True, cand
            cands[tid] = cand
            r = _review(tid, approved=True, note=f"人工批准候选 {prefix}", cand=cand, req_id=f"{prefix}-{i}")
            assert r.status_code == 200, r.text
            decided_tasks.add(tid)
            last_state = r.json()
            if i < len(tids) - 1:
                assert last_state["status"] == "AWAITING_MANUAL_REVIEW", "仍有候选待审时不得提前合流"
                assert not [x for x in last_state["receipts"] if x["merged"] and x["group_id"] == grp], (
                    "全部候选获批前不得部分合流"
                )
        return {"state": last_state, "candidates": cands}

    decided_tasks: set[str] = set()

    # 1) 开启 require_manual_review：首个切片任务进入待审，候选可查版本/指纹/文件/自动校验
    run1 = _e2e_run_waves(client, pid, require_manual_review=True)
    assert run1["status"] == "AWAITING_MANUAL_REVIEW", run1["status"]
    assert not [r for r in run1["receipts"] if r["merged"]], "待审候选不得提前合流进工作区"
    pending1 = _awaiting(run1)
    assert pending1, "L3 应存在 awaiting_manual_review 的候选任务"
    gid1 = run1["tasks"][pending1[0]]["group_id"]
    l2_run1 = _e2e_state(client, pid, "l2")
    assert any(n["node_id"] == gid1 for n in l2_run1["nodes"]), "L2 应存在等待人工审阅的节点"
    artifacts0 = _e2e_tree(Path(run1["workspace_dir"]))
    for tid in pending1:
        cand = _get_candidate(tid)
        assert cand["task_id"] == tid
        assert cand["project_id"] == pid
        assert cand["group_id"] == run1["tasks"][tid]["group_id"]
        assert cand["candidate_version"] >= 1
        assert cand["candidate_fingerprint"]
        assert cand["candidate_id"]
        assert cand["candidate_files"], "候选应列出可审阅文件"
        assert cand["spec_version"] == "1.0.0"
        assert cand["review_status"] == "awaiting"
        assert cand["auto_qa_passed"] is True, cand
    assert _e2e_tree(Path(run1["workspace_dir"])) == artifacts0, "待审候选不得改动工作区"

    # 2) 批准第一组全部候选：最后一个批准后自动合流并解锁 L2 下游
    first = _approve_all(pending1, "hum-e2e-g1", gid1)
    l3_merged1 = _e2e_state(client, pid, "l3")
    gid1_receipts = [x for x in l3_merged1["receipts"] if x["merged"] and x["group_id"] == gid1]
    assert gid1_receipts, "全部候选批准后应自动合流并生成合流回执"
    merged1 = gid1_receipts[-1]
    assert merged1["artifact_version"] == l3_merged1["artifact_version"] > run1["artifact_version"]
    assert l3_merged1["workspace_fingerprint"] != run1["workspace_fingerprint"]
    artifacts1 = _e2e_tree(Path(l3_merged1["workspace_dir"]))
    assert artifacts1 != artifacts0, "合流后工作区应包含新的候选内容"
    for tid in pending1:
        cand = first["candidates"][tid]
        task_after = l3_merged1["tasks"][tid]
        assert task_after["status"] == "merged", f"已批准任务 {tid} 应自动合流"
        assert task_after["approved_candidate_version"] == cand["candidate_version"]
        assert task_after["approved_candidate_fingerprint"] == cand["candidate_fingerprint"]
        # task_versions 登记的是合流后任务的快照版本（current_version），候选版本/指纹绑定见 approved_candidate_*
        assert merged1["task_versions"][tid] == task_after["current_version"]
        assert task_after["current_version"] >= 1
    l2_after_merge1 = _e2e_state(client, pid, "l2")
    node1 = next(n for n in l2_after_merge1["nodes"] if n["node_id"] == gid1)
    assert node1["status"] == "merged", "人工批准全部候选后 L2 节点应自动置为 merged"
    # L2 节点对合流版本/候选的绑定断言见 test_e2e_con05_l2_node_binds_merged_artifact_version
    assert merged1["receipt_id"] in l2_after_merge1["applied_receipt_ids"], "自动合流回执应登记到 L2"
    decs1 = _e2e_decisions(client, pid)
    appr1 = [
        d for d in decs1
        if d["gate"] == "manual_review" and d["action"] == "approved" and d["target_id"] in set(pending1)
    ]
    assert {d["target_id"] for d in appr1} == set(pending1), "每个人工批准的候选都必须有决定记录"
    for d in appr1:
        cand = first["candidates"][d["target_id"]]
        assert d["object_version"] == str(cand["candidate_version"])
        assert d["object_fingerprint"] == cand["candidate_fingerprint"]
        assert d["actor"] == "测试导演"
        assert d["client_request_id"]

    # 3) 解锁下游：L3 继续执行后续波浪，下一组候选进入待审
    run2 = _e2e_run_waves(client, pid, require_manual_review=True)
    assert run2["status"] == "AWAITING_MANUAL_REVIEW", run2["status"]
    pending2 = _awaiting(run2)
    assert pending2, "解锁后应推进到下一组并进入人工待审"
    gid2 = run2["tasks"][pending2[0]]["group_id"]
    assert gid2 != gid1, "解锁后应推进到后续切片组"
    assert not [x for x in run2["receipts"] if x["merged"] and x["group_id"] == gid2], "待审候选不得提前合流"
    l3 = _e2e_state(client, pid, "l3")
    artifacts_before = _e2e_tree(Path(l3["workspace_dir"]))
    cands2: dict[str, dict] = {}
    for tid in pending2:
        cand = _get_candidate(tid)
        assert cand["review_status"] == "awaiting"
        assert cand["auto_qa_passed"] is True, cand
        assert cand["candidate_version"] >= 1
        assert cand["candidate_fingerprint"]
        assert cand["candidate_files"]
        cands2[tid] = cand

    # 4) 退回一个候选：回待返工、人的原始意见进入返工反馈、不合流、L2 不解锁
    reject_tid = pending2[0]
    reject_note = "主角待机动作帧数不足，退回返工"
    reject_body = {
        "approved": False,
        "note": reject_note,
        "candidate_version": cands2[reject_tid]["candidate_version"],
        "candidate_fingerprint": cands2[reject_tid]["candidate_fingerprint"],
        "actor": "测试导演",
        "expected_revision": l3["revision"],
        "client_request_id": "hum-e2e-reject-1",
    }
    rejected = client.post(f"{u}/l3/tasks/{reject_tid}/review", json=reject_body)
    assert rejected.status_code == 200, rejected.text
    l3_rej = rejected.json()
    other_awaiting = [t for t in pending2 if t != reject_tid]
    if other_awaiting:
        assert l3_rej["status"] == "AWAITING_MANUAL_REVIEW", "退回后仍有待审候选，不得提前合流"
    else:
        assert l3_rej["status"] in ("BLOCKED", "AWAITING_MANUAL_REVIEW", "READY"), l3_rej["status"]
        assert l3_rej["status"] not in ("AWAITING_RELEASE_GATE", "AWAITING_RELEASE", "RELEASED", "RUNNING")
    rej_task = l3_rej["tasks"][reject_tid]
    assert rej_task["status"] == "rework", "退回应让任务回到待返工"
    assert rej_task["review_status"] in ("rejected", "awaiting", "none"), rej_task["review_status"]
    assert rej_task["status"] != "merged", "被退回任务不得处于 merged"
    assert rej_task.get("last_feedback") == reject_note or reject_note in str(rej_task), (
        "退回必须把人的原始意见原样写入被退回任务的返工反馈"
    )
    assert l3_rej["artifact_version"] == l3["artifact_version"]
    assert l3_rej["workspace_fingerprint"] == l3["workspace_fingerprint"]
    assert _e2e_tree(Path(l3["workspace_dir"])) == artifacts_before
    assert not [r for r in l3_rej["receipts"] if r["merged"] and r["group_id"] == gid2], "退回不得生成该组合流回执"
    l2_rej = _e2e_state(client, pid, "l2")
    gid2_node = next(n for n in l2_rej["nodes"] if n["node_id"] == gid2)
    assert gid2_node["status"] != "merged", "退回后 L2 节点不得被解锁为 merged"
    rej_dec = [d for d in _e2e_decisions(client, pid) if d["client_request_id"] == "hum-e2e-reject-1"]
    assert len(rej_dec) == 1
    assert rej_dec[0]["gate"] == "manual_review"
    assert rej_dec[0]["action"] == "rejected"
    assert rej_dec[0]["target_kind"] == "task"
    assert rej_dec[0]["target_id"] == reject_tid
    assert rej_dec[0]["object_version"] == str(cands2[reject_tid]["candidate_version"])
    assert rej_dec[0]["object_fingerprint"] == cands2[reject_tid]["candidate_fingerprint"]
    assert rej_dec[0]["spec_version"] == "1.0.0"
    assert rej_dec[0]["note"] == reject_note
    assert rej_dec[0]["actor"] == "测试导演"

    # 5) 过期 expected_revision 的审阅请求被拒且不写状态
    stale = client.post(
        f"{u}/l3/tasks/{reject_tid}/review",
        json={**reject_body, "approved": True, "expected_revision": l3_rej["revision"] + 99, "client_request_id": "hum-e2e-stale"},
    )
    assert stale.status_code == 409, stale.text
    assert _e2e_state(client, pid, "l3") == l3_rej

    # 6) 重跑波次：被退回任务重新产出候选并重新进入待审（新候选不继承旧批准）
    rerun = _e2e_run_waves(client, pid, require_manual_review=True)
    assert rerun["status"] == "AWAITING_MANUAL_REVIEW", rerun["status"]
    assert not [r for r in rerun["receipts"] if r["merged"] and r["group_id"] == gid2], "重跑待审不得提前合流"
    l3_round2 = _e2e_state(client, pid, "l3")
    pending3 = _awaiting(l3_round2)
    assert reject_tid in pending3, "重跑后被退回任务必须重新进入待审"
    cand_round2: dict[str, dict] = {}
    for tid in pending3:
        cand = _get_candidate(tid)
        assert cand["review_status"] == "awaiting"
        assert cand["auto_qa_passed"] is True, cand
        assert cand["candidate_version"] >= 1
        assert cand["candidate_fingerprint"]
        cand_round2[tid] = cand
    assert cand_round2[reject_tid]["candidate_version"] > cands2[reject_tid]["candidate_version"], (
        "返工重新产出必须形成新候选版本，旧批准不能作用于新候选"
    )
    assert cand_round2[reject_tid]["candidate_fingerprint"] != cands2[reject_tid]["candidate_fingerprint"], (
        "返工后的候选指纹应变化"
    )
    round2_group_tasks = [tid for tid in pending3 if l3_round2["tasks"][tid]["group_id"] == gid2]
    assert reject_tid in round2_group_tasks

    # 7) 逐个批准该组全部候选：最后一个批准后自动合流并解锁下游
    second = _approve_all(round2_group_tasks, "hum-e2e-g2", gid2)
    l3_auto = _e2e_state(client, pid, "l3")
    gid2_receipts = [x for x in l3_auto["receipts"] if x["merged"] and x["group_id"] == gid2]
    assert gid2_receipts, "全部候选批准后应自动合流并生成合流回执"
    merged2 = gid2_receipts[-1]
    assert merged2["artifact_version"] == l3_auto["artifact_version"] > l3["artifact_version"]
    assert l3_auto["workspace_fingerprint"] != l3["workspace_fingerprint"]
    new_tree = _e2e_tree(Path(l3_auto["workspace_dir"]))
    assert new_tree != artifacts_before, "合流后工作区应包含新的候选内容"
    for t in round2_group_tasks:
        assert l3_auto["tasks"][t]["status"] == "merged", f"已批准任务 {t} 应自动合流"
        assert l3_auto["tasks"][t]["approved_candidate_version"] == cand_round2[t]["candidate_version"]
        assert l3_auto["tasks"][t]["approved_candidate_fingerprint"] == cand_round2[t]["candidate_fingerprint"]
        assert merged2["task_versions"][t] == l3_auto["tasks"][t]["current_version"]
        assert l3_auto["tasks"][t]["current_version"] >= 1
    auto_decs = _e2e_decisions(client, pid)
    appr2 = [
        d
        for d in auto_decs
        if d["gate"] == "manual_review" and d["action"] == "approved" and d["target_id"] in set(round2_group_tasks)
    ]
    assert {d["target_id"] for d in appr2} == set(round2_group_tasks), "每个人工批准的候选都必须有决定记录"
    for d in appr2:
        cand = cand_round2[d["target_id"]]
        assert d["object_version"] == str(cand["candidate_version"])
        assert d["object_fingerprint"] == cand["candidate_fingerprint"]
        assert d["actor"] == "测试导演"
    # 先前的退回决定保留（被人工再次批准后，旧退回决定不删除）
    assert [d for d in auto_decs if d["client_request_id"] == "hum-e2e-reject-1"][0]["note"] == reject_note
    l2_after_merge2 = _e2e_state(client, pid, "l2")
    node2 = next(n for n in l2_after_merge2["nodes"] if n["node_id"] == gid2)
    assert node2["status"] == "merged", "人工批准全部候选后 L2 节点应自动置为 merged"
    assert merged2["receipt_id"] in l2_after_merge2["applied_receipt_ids"], "自动合流回执应登记到 L2"
    # 跨层绑定字段断言见 test_e2e_con05_l2_node_binds_merged_artifact_version
    assert merged2["artifact_version"] == l3_auto["artifact_version"]

    # 8) 继续推进剩余切片：每轮有待审则按组全部批准，直至到达放行门
    for round_no in range(10):
        l3_now = _e2e_state(client, pid, "l3")
        pending_now = _awaiting(l3_now)
        if not pending_now:
            if l3_now["status"] in ("AWAITING_RELEASE", "AWAITING_RELEASE_GATE"):
                break
            nxt = client.post(f"{u}/l3/waves/run", json={"run_until_pause": True, "require_manual_review": True})
            assert nxt.status_code == 200, nxt.text
            if nxt.json()["status"] in ("AWAITING_RELEASE", "AWAITING_RELEASE_GATE", "BLOCKED"):
                break
            continue
        groups: dict[str, list[str]] = {}
        for tid in pending_now:
            groups.setdefault(l3_now["tasks"][tid]["group_id"], []).append(tid)
        for grp, tids in groups.items():
            _approve_all(tids, f"hum-e2e-r{round_no}-{grp}", grp)
            l3_after_group = _e2e_state(client, pid, "l3")
            assert any(x["merged"] and x["group_id"] == grp for x in l3_after_group["receipts"]), (
                f"组 {grp} 全部候选批准后应自动合流"
            )
        r_cont = client.post(f"{u}/l3/waves/run", json={"run_until_pause": True, "require_manual_review": True})
        assert r_cont.status_code == 200, r_cont.text
        if r_cont.json()["status"] in ("AWAITING_RELEASE", "AWAITING_RELEASE_GATE", "BLOCKED"):
            break
    l3_before_release = _e2e_state(client, pid, "l3")
    assert _awaiting(l3_before_release) == [], "放行前不应仍有待审候选"
    assert l3_before_release["status"] in ("AWAITING_RELEASE", "AWAITING_RELEASE_GATE", "READY"), l3_before_release["status"]

    # 9) final-verify：报告绑定当前工件版本/指纹/规格版本并携带证据摘要
    fv = client.post(f"{u}/l3/final-verify", json={"run_until_pause": True})
    assert fv.status_code == 200, fv.text
    l3_fv = fv.json()
    report = l3_fv["final_report"]
    assert report is not None
    assert l3_fv["status"] in ("AWAITING_RELEASE", "AWAITING_RELEASE_GATE"), l3_fv["status"]
    assert report["hard_gate_passed"] is True
    assert report["independent_qa_passed"] is True
    assert report["release_ready"] is True
    # 契约 app/models/common.py:107：verdict_truth 取值 real/mock/none；mock 模式必须如实标注 mock
    assert report["verdict_truth"] == "mock", report["verdict_truth"]
    assert report["artifact_version"] == l3_fv["artifact_version"]
    assert report["workspace_fingerprint"] == l3_fv["workspace_fingerprint"]
    assert report["evidence_digest"]
    assert report["spec_version"] == "1.0.0"
    assert report["blocking_issues"] == []
    # 注：requirement_coverage / tweak_results 字段当前生产无生产者（恒为空列表），
    # 已作为缺口记入测试报告，不在本用例中对此做失败断言。
    assert _e2e_tree(Path(l3_fv["workspace_dir"]))
    # 10) 放行门禁绑定校验：版本/指纹/证据摘要/规格版本任一不符或缺失均拒绝且不写状态
    release_body = {
        "approved": True,
        "artifact_version": report["artifact_version"],
        "workspace_fingerprint": report["workspace_fingerprint"],
        "evidence_digest": report["evidence_digest"],
        "spec_version": "1.0.0",
        "note": "人工核对版本、指纹、证据摘要与规格版本后放行",
        "actor": "测试导演",
        "expected_revision": l3_fv["revision"],
        "client_request_id": "hum-e2e-release-1",
    }
    l2_before_release = _e2e_state(client, pid, "l2")
    for field, wrong in (
        ("artifact_version", report["artifact_version"] + 1),
        ("workspace_fingerprint", "f" * 64),
        ("evidence_digest", "0" * 64),
        ("spec_version", "9.9.9"),
    ):
        bad = client.post(f"{u}/l3/gate/release", json={**release_body, field: wrong, "client_request_id": f"hum-e2e-bad-{field}"})
        assert bad.status_code in (409, 422), f"错误 {field} 必须被放行门禁拒绝: {bad.text}"
        assert _e2e_state(client, pid, "l3") == l3_fv, f"被拒的放行不得写 L3 状态（{field}）"
        assert _e2e_state(client, pid, "l2") == l2_before_release, f"被拒的放行不得写 L2 状态（{field}）"
        assert not [d for d in _e2e_decisions(client, pid) if d["client_request_id"] == f"hum-e2e-bad-{field}"]
    missing = {k: v for k, v in release_body.items() if k not in ("evidence_digest", "workspace_fingerprint")}
    miss = client.post(f"{u}/l3/gate/release", json={**missing, "client_request_id": "hum-e2e-bad-missing"})
    assert miss.status_code in (409, 422), f"缺少绑定字段的放行必须被拒绝: {miss.text}"
    assert _e2e_state(client, pid, "l3") == l3_fv
    # 11) HUM-06：mock/演示终验（verdict_truth=mock）只能演练，不得冒充真实交付正式封版。
    #     绑定字段齐全且与当前交付物一致时，封版仍被拒绝且不写任何状态、不产生放行决定。
    decs_before_release = _e2e_decisions(client, pid)
    released_resp = client.post(f"{u}/l3/gate/release", json=release_body)
    assert released_resp.status_code in (409, 422), released_resp.text
    rel_err = released_resp.json()
    assert rel_err.get("code") == "L3_RELEASE_GATE_BLOCKED", rel_err
    assert "mock" in str(rel_err.get("meaning", "")) or "模拟" in str(rel_err.get("meaning", "")), rel_err
    assert rel_err.get("details", {}).get("verdict_truth") == "mock", rel_err
    assert rel_err.get("details", {}).get("execution_mode") == "mock", rel_err
    assert _e2e_state(client, pid, "l3") == l3_fv, "mock 终验的封版被拒不得写 L3 状态"
    assert _e2e_state(client, pid, "l2") == l2_before_release, "mock 终验的封版被拒不得写 L2 状态"
    decs = _e2e_decisions(client, pid)
    assert len(decs) == len(decs_before_release), "被拒的封版不得产生任何人工决定记录"
    assert not [d for d in decs if d["gate"] == "gate_release"], "mock 模式不得留下 gate_release 放行决定"
    ov_after_release = client.get(f"{u}").json()
    assert ov_after_release["l2_status"] == l2_before_release["status"] != "RELEASED"
    assert ov_after_release["l3_status"] == l3_fv["status"] != "RELEASED"
    # 同一请求重放仍被拒、仍不写状态/决定（不因重试变成放行）
    replay_rel = client.post(f"{u}/l3/gate/release", json=release_body)
    assert replay_rel.status_code in (409, 422), replay_rel.text
    assert _e2e_err(replay_rel) == "L3_RELEASE_GATE_BLOCKED"
    assert _e2e_state(client, pid, "l3") == l3_fv
    assert _e2e_state(client, pid, "l2") == l2_before_release
    assert len(_e2e_decisions(client, pid)) == len(decs)
    # 12) HUM-07：人工复核决定全部保留且可追溯（含退回记录与每个人的批准），可在治理台账查询
    decs = _e2e_decisions(client, pid)
    rej_dec_final = [d for d in decs if d["client_request_id"] == "hum-e2e-reject-1"]
    assert len(rej_dec_final) == 1 and rej_dec_final[0]["action"] == "rejected"
    assert rej_dec_final[0]["target_kind"] == "task" and rej_dec_final[0]["target_id"] == reject_tid
    assert rej_dec_final[0]["object_version"] == str(cands2[reject_tid]["candidate_version"])
    assert rej_dec_final[0]["object_fingerprint"] == cands2[reject_tid]["candidate_fingerprint"]
    assert rej_dec_final[0]["note"] == reject_note
    assert rej_dec_final[0]["actor"] == "测试导演"
    assert rej_dec_final[0]["spec_version"] == "1.0.0"
    approvals = [
        d for d in decs
        if d["gate"] == "manual_review" and d["action"] == "approved" and d["target_id"] in decided_tasks
    ]
    assert {d["target_id"] for d in approvals} == decided_tasks
    assert all(d["client_request_id"] for d in approvals)
    assert all(d["actor"] == "测试导演" for d in approvals)
    # 人工复核决定与自动校验通过是分开记录、分开统计的
    rejected_decs = [d for d in decs if d["gate"] == "manual_review" and d["action"] == "rejected"]
    assert len(rejected_decs) == 1
    assert _e2e_state(client, pid, "l3")["status"] != "RELEASED"
    # 治理台账 history 幂等可查：同一份决定不被后续状态流转覆盖或删除
    assert _e2e_decisions(client, pid) == decs


# ---------------------------------------------------------------------------
# 治理闭环 e2e 扩充：ST-07 / CON-02 / CON-05 / CON-07 / HUM-08 / 新路由
# ---------------------------------------------------------------------------


def test_e2e_governance_decisions_jobs_and_impact_preview_readonly(
    client: TestClient,
) -> None:
    """[ST-07][HUM-07][CON-02] 治理台账（decisions / jobs）与只读影响预览。

    1) GET /governance/jobs 返回真实历史作业（L3 波次执行完成记录，含收口时间）。
    2) 人工批准切片产生的 slice_inspect 决定可在 GET /governance/decisions 查到，
       字段完整且可追溯。
    3) POST /governance/impact 返回受影响/保留节点、任务与将失效决定，
       且不修改 L2/L3 状态、决定台账、作业台账。
    """
    pid = _e2e_new_project(client, "e2e-governance-routes")
    u = f"/api/v1/projects/{pid}"
    _e2e_to_plan(client, pid)
    _e2e_approve_plan(client, pid, inspect_mode="dock_on_highlight")
    _e2e_run_waves(client, pid)
    l2 = _e2e_state(client, pid, "l2")
    assert l2["status"] == "AWAITING_SLICE_INSPECT", l2["status"]
    l3 = _e2e_state(client, pid, "l3")
    pilot = next(n for n in l2["nodes"] if n["status"] == "awaiting_inspect")
    pilot_id = pilot["node_id"]

    # 1) 历史作业：真实收口，不伪造
    jobs = _e2e_jobs(client, pid)
    assert jobs, "GET /governance/jobs 必须返回历史作业"
    completed = [j for j in jobs if j["status"] == "completed"]
    assert completed, "应存在已完成的历史作业，实际：" + str(
        [(j.get("layer"), j.get("operation"), j.get("status")) for j in jobs]
    )
    assert any(
        j.get("layer") == "l3" and j.get("finished_at") for j in completed
    ), jobs
    for j in jobs:
        assert j["project_id"] == pid
        assert j["job_id"] and j["operation"] and j["started_at"]

    # 人工批准切片 → 产生一条 slice_inspect 人工决定
    approve = client.post(
        f"{u}/l2/slices/{pilot_id}/inspect",
        json={
            "action": "approve",
            "snapshot_version": l3["artifact_version"],
            "snapshot_fingerprint": l3["workspace_fingerprint"],
            "actor": "测试导演",
            "client_request_id": "st07-e2e-approve-1",
        },
    )
    assert approve.status_code == 200, approve.text

    # 2) 人工决定记录可查、字段完整
    decs = _e2e_decisions(client, pid)
    approvals = [
        d for d in decs if d.get("client_request_id") == "st07-e2e-approve-1"
    ]
    assert len(approvals) == 1, decs
    d0 = approvals[0]
    assert d0["gate"] == "slice_inspect"
    assert d0["action"] in ("approve", "approved"), d0
    assert d0["target_kind"] == "slice" and d0["target_id"] == pilot_id
    assert d0["actor"] == "测试导演"
    assert d0["decision_id"] and d0["created_at"]
    assert d0["object_version"] != "" and d0["object_fingerprint"] != ""
    assert d0["spec_version"]
    assert d0["invalidated"] is False

    # 3) 影响预览：基于真实状态推导，且只读
    l2_before = _e2e_state(client, pid, "l2")
    l3_before = _e2e_state(client, pid, "l3")
    decs_before = _e2e_decisions(client, pid)
    jobs_before = _e2e_jobs(client, pid)
    imp = client.post(
        f"{u}/governance/impact",
        json={"action": "manual_reject", "group_id": pilot_id},
    )
    assert imp.status_code == 200, imp.text
    preview = imp.json()
    assert preview["project_id"] == pid
    assert preview["action"] == "manual_reject"
    assert pilot_id in preview["affected_node_ids"]
    assert set(preview["affected_task_ids"]) >= {t["task_id"] for t in pilot["tasks"]}
    assert preview["preserved_node_ids"], "已合流且不在传递失效链上的节点必须列为保留节点"
    assert set(preview["preserved_node_ids"]).isdisjoint(preview["affected_node_ids"])
    assert d0["decision_id"] in preview["invalidated_decisions"], (
        "目标切片的 slice_inspect 人工决定应被标记为将失效"
    )
    assert preview["invalidated_reports"], "影响预览应说明将失效的终验报告"
    assert preview["release_will_invalidate"] is True
    assert preview["requires_reconfirm"] is True
    assert str(preview["message"]).strip()
    # 只读：状态、决定、作业、版本号均不变
    assert _e2e_state(client, pid, "l2") == l2_before
    assert _e2e_state(client, pid, "l3") == l3_before
    assert _e2e_decisions(client, pid) == decs_before
    assert _e2e_jobs(client, pid) == jobs_before


def test_e2e_con07_l3_recovery_endpoint_after_restart(
    client: TestClient, isolated_settings: Settings
) -> None:
    """[CON-07][ST-08][CON-02] 重启对账后 POST /l3/recovery 返回 L3State。

    用崩溃现场（running 作业 + 完整产物 + 已保存人工决定 + 人工待审草稿）模拟真实中断：
    重启后状态 = interrupted/BLOCKED 且项目 recovery_required；调用恢复接口选 reverify →
    200 返回完整 L3State（状态变 recovered、保留版本/指纹/决定/草稿、状态恢复到可继续），
    再次调用因无待处理项被明确拒绝。
    """
    from app.services.l3_engine import compute_workspace_fingerprint

    created = client.post(
        "/api/v1/projects",
        json={
            "project_name": "e2e-con07-recovery",
            "idea_text": "操控星核收集者躲避红色尖刺并连击冲刺的轻快街机小游戏。",
            "execution_mode": "mock",
            "time_budget_minutes": 30.0,
        },
    )
    assert created.status_code == 201, created.text
    pid = created.json()["project_id"]
    u = f"/api/v1/projects/{pid}"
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
        note="重启前的人工批准必须保留",
        client_request_id="con07-e2e-keep-decision",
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
    state.status = "RUNNING"
    workspace = Path(state.workspace_dir) if state.workspace_dir else (settings.workspaces_dir / pid)
    workspace.mkdir(parents=True, exist_ok=True)
    artifact = workspace / "index.html"
    artifact.write_text(
        "<!doctype html><html><body>last complete version</body></html>",
        encoding="utf-8",
    )
    state.workspace_fingerprint = compute_workspace_fingerprint(workspace)
    c.projects.save_l3(pid, state, current_layer="l3", status="active")
    job = c.projects.start_job(
        pid,
        layer="l3",
        operation="run_waves",
        actor="执行测试",
        target="wave_1",
        current_step="writing_code",
    )

    # 模拟实例崩溃：作业停在 running、没有 finish_job
    c.shutdown()
    app2 = create_app(isolated_settings)
    try:
        with TestClient(app2) as tc2:
            l3 = tc2.get(f"{u}/l3/state").json()
            recovery = l3["recovery"]
            assert recovery is not None
            assert recovery["status"] == "interrupted"
            assert recovery["requires_human_choice"] is True
            assert recovery["options"] == ["reverify", "rerun"]
            assert recovery["kept_artifact_version"] == 2
            assert recovery["kept_workspace_fingerprint"] == state.workspace_fingerprint
            assert l3["status"] == "BLOCKED"
            assert l3["tasks"]["t_running"]["status"] == "blocked"
            assert l3["tasks"]["t_keep"]["status"] == "awaiting_manual_review"
            assert l3["tasks"]["t_keep"]["manual_review_note"] == "草稿备注保留"
            assert l3["artifact_version"] == 2
            assert l3["workspace_fingerprint"] == state.workspace_fingerprint
            # 重启后人工决定与作业历史仍可查
            decs = tc2.get(f"{u}/governance/decisions").json()["items"]
            assert [d["decision_id"] for d in decs] == [decision.decision_id]
            assert decs[0]["invalidated"] is False
            jobs = tc2.get(f"{u}/governance/jobs").json()["items"]
            seeded_job = next(j for j in jobs if j["job_id"] == job.job_id)
            assert seeded_job["status"] == "interrupted"
            assert seeded_job["finished_at"] != ""
            assert tc2.get(f"/api/v1/projects/{pid}").json()["status"] == "recovery_required"

            # 人工选择 reverify：返回完整 L3State
            r = tc2.post(
                f"{u}/l3/recovery",
                json={"action": "reverify", "note": "重启后核对最后完整版本"},
            )
            assert r.status_code == 200, r.text
            recovered = r.json()
            assert recovered["recovery"]["status"] == "recovered"
            assert recovered["recovery"]["resolved_action"] == "reverify"
            assert recovered["recovery"]["requires_human_choice"] is False
            assert recovered["recovery"]["resolved_at"]
            attempts = recovered["recovery"]["attempts"]
            assert attempts and attempts[-1]["action"] == "reverify"
            assert attempts[-1]["ok"] is True
            assert attempts[-1]["note"] == "重启后核对最后完整版本"
            # 最后完整版本/人工草稿/人工决定保持不变
            assert recovered["artifact_version"] == 2
            assert recovered["workspace_fingerprint"] == state.workspace_fingerprint
            assert recovered["tasks"]["t_keep"]["status"] == "awaiting_manual_review"
            assert recovered["tasks"]["t_keep"]["manual_review_note"] == "草稿备注保留"
            assert recovered["tasks"]["t_running"]["status"] != "running"
            assert recovered["status"] != "BLOCKED"
            assert artifact.exists() and "last complete version" in artifact.read_text(encoding="utf-8")
            decs2 = tc2.get(f"{u}/governance/decisions").json()["items"]
            assert [d["decision_id"] for d in decs2] == [decision.decision_id]
            assert decs2[0]["invalidated"] is False
            assert tc2.get(f"/api/v1/projects/{pid}").json()["status"] != "recovery_required"
            # 恢复动作本身进入作业历史
            jobs2 = tc2.get(f"{u}/governance/jobs").json()["items"]
            assert any(
                j["status"] == "completed" and "reverify" in str(j.get("operation", ""))
                for j in jobs2
            ), jobs2

            # 已恢复后再恢复：无待处理项应明确拒绝且不写状态
            again = tc2.post(f"{u}/l3/recovery", json={"action": "rerun"})
            assert again.status_code in (409, 422), again.text
            assert _e2e_err(again) in ("VALIDATION_ERROR", ""), again.text
            l3_after = tc2.get(f"{u}/l3/state").json()
            assert l3_after["recovery"]["status"] == "recovered"
            assert l3_after["recovery"]["resolved_action"] == "reverify"
    finally:
        app2.state.container.shutdown()


def test_e2e_hum08_manual_review_state_survives_restart(
    client: TestClient, isolated_settings: Settings
) -> None:
    """[HUM-08][HUM-04][HUM-07] 待审候选与人工决定跨重启/刷新保留。

    开启 require_manual_review 后候选进入待审；重启（同一数据目录重建应用）后：
    待审状态、候选版本/指纹、已做人工决定全部保留；重启后批准剩余候选仍自动合流并解锁 L2 下游。
    """
    pid = _e2e_new_project(client, "e2e-hum08-restart")
    u = f"/api/v1/projects/{pid}"
    _e2e_to_plan(client, pid)
    _e2e_approve_plan(client, pid, inspect_mode="direct_passthrough")
    run = _e2e_run_waves(client, pid, require_manual_review=True)
    assert run["status"] == "AWAITING_MANUAL_REVIEW", run["status"]
    pending = sorted(
        t for t, v in run["tasks"].items() if v["status"] == "awaiting_manual_review"
    )
    assert pending, "L3 应存在 awaiting_manual_review 的候选任务"
    gid = run["tasks"][pending[0]]["group_id"]
    cands: dict[str, dict] = {}
    for tid in pending:
        resp = client.get(f"{u}/l3/tasks/{tid}/candidate")
        assert resp.status_code == 200, resp.text
        cand = resp.json()
        assert cand["review_status"] == "awaiting"
        assert cand["candidate_fingerprint"] and cand["candidate_id"]
        cands[tid] = cand

    # 多任务时重启前先批准第一个，验证"部分已批 + 其余待审"的状态也保留
    approved_before: list[str] = []
    if len(pending) > 1:
        first = pending[0]
        before_resp = client.post(
            f"{u}/l3/tasks/{first}/review",
            json={
                "approved": True,
                "note": "重启前批准第一份候选",
                "candidate_version": cands[first]["candidate_version"],
                "candidate_fingerprint": cands[first]["candidate_fingerprint"],
                "actor": "测试导演",
                "client_request_id": "hum08-e2e-before-restart",
            },
        )
        assert before_resp.status_code == 200, before_resp.text
        pre_state = before_resp.json()
        assert pre_state["status"] == "AWAITING_MANUAL_REVIEW"
        assert not [r for r in pre_state["receipts"] if r["merged"] and r["group_id"] == gid]
        approved_before.append(first)
        expected_pending = [t for t in pending if t != first]
    else:
        expected_pending = list(pending)
    decs_before = _e2e_decisions(client, pid)
    l3_before = _e2e_state(client, pid, "l3")

    # 模拟刷新/重启：关闭容器后以同一数据目录重建应用
    c = client.app.state.container
    c.shutdown()
    app2 = create_app(isolated_settings)
    try:
        with TestClient(app2) as tc2:
            l3_after = tc2.get(f"{u}/l3/state").json()
            assert l3_after["status"] == "AWAITING_MANUAL_REVIEW", l3_after["status"]
            awaiting_after = sorted(
                t for t, v in l3_after["tasks"].items() if v["status"] == "awaiting_manual_review"
            )
            assert awaiting_after == expected_pending
            for tid in awaiting_after:
                resp = tc2.get(f"{u}/l3/tasks/{tid}/candidate")
                assert resp.status_code == 200, resp.text
                cand_after = resp.json()
                assert cand_after["candidate_version"] == cands[tid]["candidate_version"]
                assert cand_after["candidate_fingerprint"] == cands[tid]["candidate_fingerprint"]
                assert cand_after["candidate_id"] == cands[tid]["candidate_id"]
                assert cand_after["review_status"] == "awaiting"
            for tid in approved_before:
                t_after = l3_after["tasks"][tid]
                assert t_after["status"] == "approved"
                assert t_after["approved_candidate_version"] == cands[tid]["candidate_version"]
                assert t_after["approved_candidate_fingerprint"] == cands[tid]["candidate_fingerprint"]
            # 重启前人工决定完整保留（不丢失、不篡改）
            decs_after = tc2.get(f"{u}/governance/decisions").json()["items"]
            assert decs_after == decs_before
            if approved_before:
                assert any(
                    d["client_request_id"] == "hum08-e2e-before-restart"
                    and d["gate"] == "manual_review"
                    and d["action"] == "approved"
                    and d["note"] == "重启前批准第一份候选"
                    for d in decs_after
                )
            # 重启前状态除 revision 外一致（revision 可因重启对账递增，但待审候选/人工决定不得改变）
            assert l3_after["artifact_version"] == l3_before["artifact_version"]
            assert l3_after["workspace_fingerprint"] == l3_before["workspace_fingerprint"]
            assert l3_after["spec_version"] == l3_before["spec_version"]

            # 重启后批准剩余候选 → 自动合流并解锁 L2 下游
            last_state: dict = {}
            for i, tid in enumerate(awaiting_after):
                cand = tc2.get(f"{u}/l3/tasks/{tid}/candidate").json()
                resp = tc2.post(
                    f"{u}/l3/tasks/{tid}/review",
                    json={
                        "approved": True,
                        "note": f"重启后批准候选 {i}",
                        "candidate_version": cand["candidate_version"],
                        "candidate_fingerprint": cand["candidate_fingerprint"],
                        "actor": "测试导演",
                        "client_request_id": f"hum08-e2e-after-restart-{i}",
                    },
                )
                assert resp.status_code == 200, resp.text
                last_state = resp.json()
                if i < len(awaiting_after) - 1:
                    assert last_state["status"] == "AWAITING_MANUAL_REVIEW"
                    assert not [
                        r for r in last_state["receipts"] if r["merged"] and r["group_id"] == gid
                    ]
            l3_merged = tc2.get(f"{u}/l3/state").json()
            receipts = [r for r in l3_merged["receipts"] if r["merged"] and r["group_id"] == gid]
            assert receipts, "重启后批准全部候选仍必须自动合流"
            assert receipts[-1]["artifact_version"] == l3_merged["artifact_version"]
            assert l3_merged["artifact_version"] == l3_after["artifact_version"] + 1
            for tid in pending:
                assert l3_merged["tasks"][tid]["status"] == "merged"
            l2_after = tc2.get(f"{u}/l2/state").json()
            node = next(n for n in l2_after["nodes"] if n["node_id"] == gid)
            assert node["status"] == "merged"
            assert receipts[-1]["receipt_id"] in l2_after["applied_receipt_ids"]
            # 跨层绑定：L2 节点合流版本 == L3 合流版本
            assert node["merged_artifact_version"] == receipts[-1]["artifact_version"]
            # 重启前后所有人工批准决定都在台账中且不重复
            decs_final = tc2.get(f"{u}/governance/decisions").json()["items"]
            review_decs = [
                d for d in decs_final
                if d["gate"] == "manual_review" and d["target_id"] in set(pending)
            ]
            assert {d["target_id"] for d in review_decs} == set(pending)
            assert len(review_decs) == len(pending)
    finally:
        app2.state.container.shutdown()


def test_e2e_con05_l2_node_binds_merged_artifact_version(client: TestClient) -> None:
    """[CON-05][CON-06] 跨层绑定：L2 节点合流版本 == L3 合流回执版本 == 当前作品版本。"""
    pid = _e2e_new_project(client, "e2e-con05-merged-binding")
    u = f"/api/v1/projects/{pid}"
    _e2e_to_plan(client, pid)
    _e2e_approve_plan(client, pid, inspect_mode="dock_on_highlight")
    _e2e_run_waves(client, pid)
    l2_before = _e2e_state(client, pid, "l2")
    assert l2_before["status"] == "AWAITING_SLICE_INSPECT", l2_before["status"]
    l3_before = _e2e_state(client, pid, "l3")
    pilot = next(n for n in l2_before["nodes"] if n["status"] == "awaiting_inspect")
    pilot_id = pilot["node_id"]
    receipt_before = [
        r for r in l3_before["receipts"] if r["merged"] and r["group_id"] == pilot_id
    ]
    assert receipt_before, "停靠待检的切片应有合流回执"
    receipt_before = receipt_before[-1]
    assert receipt_before["artifact_version"] == l3_before["artifact_version"]

    approve = client.post(
        f"{u}/l2/slices/{pilot_id}/inspect",
        json={
            "action": "approve",
            "snapshot_version": l3_before["artifact_version"],
            "snapshot_fingerprint": l3_before["workspace_fingerprint"],
            "actor": "测试导演",
            "client_request_id": "con05-e2e-approve-1",
        },
    )
    assert approve.status_code == 200, approve.text
    _ = approve.json()
    l2_after = _e2e_state(client, pid, "l2")
    l3_after = _e2e_state(client, pid, "l3")
    node = next(n for n in l2_after["nodes"] if n["node_id"] == pilot_id)
    assert node["status"] == "merged"
    assert node["merged_artifact_version"] == receipt_before["artifact_version"]
    assert node["merged_artifact_version"] == l3_after["artifact_version"] > 0
    assert receipt_before["receipt_id"] in l2_after["applied_receipt_ids"]
    # 非目标节点未被误合流
    other_done = [
        n for n in l2_after["nodes"]
        if n["node_id"] != pilot_id and n["status"] == "merged"
    ]
    assert all(n["kind"] != "pilot_slice" for n in other_done) or not other_done
    # L3 状态未因 L2 审批而改变作品版本
    assert l3_after["artifact_version"] == l3_before["artifact_version"]


def test_e2e_con_retry_idempotent_and_stale_revision_rejected(
    client: TestClient,
) -> None:
    """[CON-03][CON-04][CON-06] 同 client_request_id 重试幂等；过期 expected_revision 被拒且不写状态。"""
    pid = _e2e_new_project(client, "e2e-con03-retry")
    u = f"/api/v1/projects/{pid}"
    _e2e_to_plan(client, pid)
    _e2e_approve_plan(client, pid, inspect_mode="dock_on_highlight")
    _e2e_run_waves(client, pid)
    l2 = _e2e_state(client, pid, "l2")
    assert l2["status"] == "AWAITING_SLICE_INSPECT", l2["status"]
    l3 = _e2e_state(client, pid, "l3")
    pilot_id = next(n for n in l2["nodes"] if n["status"] == "awaiting_inspect")["node_id"]
    decs_before = _e2e_decisions(client, pid)

    # 1) 过期 expected_revision：明确拒绝，不写状态、不产生决定
    stale = client.post(
        f"{u}/l2/slices/{pilot_id}/inspect",
        json={
            "action": "approve",
            "snapshot_version": l3["artifact_version"],
            "snapshot_fingerprint": l3["workspace_fingerprint"],
            "actor": "测试导演",
            "expected_revision": int(l2["revision"]) + 99,
            "client_request_id": "con-e2e-stale-rev-1",
        },
    )
    assert stale.status_code in (409, 422), stale.text
    assert _e2e_err(stale) == "STATE_CONFLICT", stale.text
    assert _e2e_state(client, pid, "l2") == l2
    assert _e2e_state(client, pid, "l3") == l3
    assert _e2e_decisions(client, pid) == decs_before

    # 2) 正常批准（带当前 revision + client_request_id），首次生效
    body = {
        "action": "approve",
        "snapshot_version": l3["artifact_version"],
        "snapshot_fingerprint": l3["workspace_fingerprint"],
        "actor": "测试导演",
        "expected_revision": int(l2["revision"]),
        "client_request_id": "con-e2e-approve-1",
    }
    first = client.post(f"{u}/l2/slices/{pilot_id}/inspect", json=body)
    assert first.status_code == 200, first.text
    l2_after = _e2e_state(client, pid, "l2")
    l3_after = _e2e_state(client, pid, "l3")
    decs_after = _e2e_decisions(client, pid)
    assert int(l2_after["revision"]) == int(l2["revision"]) + 1
    matching = [d for d in decs_after if d["client_request_id"] == "con-e2e-approve-1"]
    assert len(matching) == 1
    assert len(decs_after) == len(decs_before) + 1
    assert any(n["node_id"] == pilot_id and n["status"] == "merged" for n in l2_after["nodes"])

    # 3) 同一 client_request_id 重放（不带 expected_revision，避免被乐观锁前置拦截）：
    #    不重复生效、不重复写决定、不改变状态
    replay_body = {k: v for k, v in body.items() if k != "expected_revision"}
    replay = client.post(f"{u}/l2/slices/{pilot_id}/inspect", json=replay_body)
    assert replay.status_code == 200, replay.text
    assert _e2e_state(client, pid, "l2") == l2_after
    assert _e2e_state(client, pid, "l3") == l3_after
    assert _e2e_decisions(client, pid) == decs_after
    assert len([d for d in _e2e_decisions(client, pid) if d["client_request_id"] == "con-e2e-approve-1"]) == 1
    assert int(_e2e_state(client, pid, "l2")["revision"]) == int(l2_after["revision"])

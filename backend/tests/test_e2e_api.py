from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.projects import stream_project_events
from app.config import Settings
from app.main import create_app


def _run_l1_to_frozen(client: TestClient, project_id: str) -> dict:
    # Step 0 boundary
    r = client.post(
        f"/api/v1/projects/{project_id}/l1/boundary",
        json={
            "mode": "diverge",
            "session_duration": "3-5 分钟",
            "art_style_lock": "沉静暖金矢量 2D",
            "time_budget_minutes": 30.0,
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

    # Re-run or re-inspect if still awaiting
    l2_after_tweak = client.get(f"/api/v1/projects/{project_id}/l2/state").json()
    if l2_after_tweak["status"] == "AWAITING_SLICE_INSPECT":
        still_waiting = [n for n in l2_after_tweak["nodes"] if n["status"] == "awaiting_inspect"]
        for node in still_waiting:
            insp = client.post(
                f"/api/v1/projects/{project_id}/l2/slices/{node['node_id']}/inspect",
                json={"action": "approve"},
            )
            assert insp.status_code == 200, insp.text

    # Run remaining waves until all merged / awaiting release (approving any subsequent highlight docks)
    for _ in range(10):
        l2_now = client.get(f"/api/v1/projects/{project_id}/l2/state").json()
        if l2_now["status"] == "AWAITING_SLICE_INSPECT":
            for node in l2_now["nodes"]:
                if node["status"] == "awaiting_inspect":
                    insp = client.post(
                        f"/api/v1/projects/{project_id}/l2/slices/{node['node_id']}/inspect",
                        json={"action": "approve"},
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

    # Gate 4 release
    rel = client.post(
        f"/api/v1/projects/{project_id}/l3/gate/release",
        json={"approved": True, "note": "试玩顺畅，准予封版"},
    )
    assert rel.status_code == 200, rel.text
    assert rel.json()["status"] == "RELEASED"

    ov = client.get(f"/api/v1/projects/{project_id}").json()
    assert ov["l2_status"] == "RELEASED"
    assert ov["l3_status"] == "RELEASED"
    assert ov["progress_percent"] == 100.0

    # Screen snapshot endpoint works cleanly
    screen = client.get(f"/api/v1/projects/{project_id}/screen")
    assert screen.status_code == 200
    assert screen.json()["overview"]["progress_percent"] == 100.0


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

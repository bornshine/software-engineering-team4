"""Regression tests for customer-level WAITING_DISPOSITION backend features.

Covers:
1. Lightweight snapshot compact ``blocking`` + /live-status ``diagnostic_summary``
   and ``disposition_kind`` (including legacy retry-exhausted SCREEN_REJECTED).
2. ``retryround`` / ``reset_autorun_retries`` optional ``guidance`` injection
   (preserving prior failure feedback) and optional ``override_model``.
3. ``GET .../model-options`` healthy/independent filtering, mock/empty honest
   degradation, strict override independence and one-shot consume on submit.
4. ``GET .../diagnostic`` recursive secret scrubbing and zero business side effects.
5. Old ``_service_state.reset_autorun_retries`` removed and server reset paths
   unified on ``_service_review._reset_autorun_retries``.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane.ai import ExecutionAiRunner, Roster
from execution_plane.server import ExecutionRequestHandler, StandaloneExecutionRuntime
from execution_plane.service import ExecutionService
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
V2_TPL = ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
TASK = "TECH-001"


class _MemoryConnection:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.sent = bytearray()

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self._data)

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _http_request(rt, method: str, path: str, body=None):
    raw_body = b""
    headers = [
        "Host: 127.0.0.1",
        "Connection: close",
    ]
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers.extend([
            "Content-Type: application/json",
            f"Content-Length: {len(raw_body)}",
        ])
    req = (
        f"{method} {path} HTTP/1.1\r\n"
        + "\r\n".join(headers)
        + "\r\n\r\n"
    ).encode("utf-8") + raw_body
    conn = _MemoryConnection(req)
    server_obj = SimpleNamespace(runtime=rt)
    handler_cls = ExecutionRequestHandler
    if method == "POST":
        handler_cls(conn, ("127.0.0.1", 10000), server_obj)
    else:
        handler_cls(conn, ("127.0.0.1", 10000), server_obj)
    resp = HTTPResponse(_MemoryConnection(bytes(conn.sent)))
    resp.begin()
    payload = resp.read()
    parsed = None
    try:
        parsed = json.loads(payload.decode("utf-8")) if payload else None
    except Exception:
        parsed = None
    return resp.status, parsed, payload


def _roster_payload(*, reviewer_model: str = "glm-5.4",
                    total_qa_model: str = "deepseek-v4.1-flash",
                    producer_model: str = "qwen3.8-max",
                    mode: str = "live") -> dict:
    base = {
        "adapter": "api",
        "provider": "magpie",
        "api_base": "http://127.0.0.1:3425/v1",
        "api_key_env": "MAGPIE_API_KEY",
    }
    return {
        "mode": mode,
        "producers": [
            {"id": kind, "discipline": kind, "model": producer_model, **base}
            for kind in ("system", "narrative", "art", "audio")
        ],
        "reviewers": {
            kind: {"model": reviewer_model, **base}
            for kind in ("system", "narrative", "art", "audio")
        },
        "dispatch": {"model": "deepseek-v4.1-flash", **base},
        "merge": {"model": "kimi-k2.7-code", **base},
        "total_qa": {"model": total_qa_model, **base},
    }


def _pool_entry(mid: str, model: str, *, provider: str = "magpie",
                adapter: str = "api", enabled: bool = True,
                available: bool = True, probe_status: str = "ok",
                label: str | None = None, **extra) -> dict:
    entry = {
        "id": mid,
        "adapter": adapter,
        "provider": provider,
        "model": model,
        "api_base": "http://127.0.0.1:3425/v1" if provider == "magpie" else "",
        "api_key_env": "MAGPIE_API_KEY",
        "enabled": enabled,
        "available": available,
        "modality": "chat",
        "probe_status": probe_status,
        "label": label or model,
    }
    entry.update(extra)
    return entry


def _pool_file(tmp: Path) -> Path:
    entries = [
        _pool_entry("magpie::auto/kimi-k3", "auto/kimi-k3", label="Kimi K3"),
        # Same provider+model as the system reviewer -> must be rejected.
        _pool_entry("magpie::auto/glm-5.4", "auto/glm-5.4"),
        # Same family (glm) as reviewer but different model -> must be rejected.
        _pool_entry("magpie::auto/glm-5.3", "auto/glm-5.3"),
        # Same family as total_qa -> must be rejected.
        _pool_entry("magpie::auto/deepseek-v4.1-flash", "auto/deepseek-v4.1-flash"),
        # Same family (deepseek) as total_qa different model -> rejected.
        _pool_entry("magpie::auto/deepseek-v4.2", "auto/deepseek-v4.2"),
        # Unprobed / disabled / banned entries -> rejected.
        _pool_entry("magpie::auto/minimax-m4", "auto/minimax-m4", probe_status=""),
        _pool_entry("magpie::auto/qwen3.8-max", "auto/qwen3.8-max", enabled=False),
    ]
    path = tmp / "pool.json"
    path.write_text(json.dumps({
        "strategy": "free_diverse",
        "single_model_id": "",
        "overrides": {},
        "custom_endpoints": [],
        "models": entries,
        "discovery_filter_prefs": {
            "allow_cli": False,
            "exclude_expensive": False,
            "allow_non_magpie": False,
        },
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _write_pool_at(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "strategy": "free_diverse",
        "single_model_id": "",
        "overrides": {},
        "custom_endpoints": [],
        "models": [
            _pool_entry("magpie::auto/kimi-k3", "auto/kimi-k3", label="Kimi K3"),
        ],
        "discovery_filter_prefs": {
            "allow_cli": False,
            "exclude_expensive": False,
            "allow_non_magpie": False,
        },
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class _RuntimeFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="se-customer-disp-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _runtime(self, *, force_mock: bool = True, config_extra=None):
        self._rt_seq = getattr(self, "_rt_seq", 0) + 1
        cfg = {
            "state_root": str(self.tmp / f"state_{self._rt_seq}"),
            "execution_templates": [str(V2_TPL)],
            "integration_owner": "execution",
            "execution_reconcile_interval_seconds": 0,
        }
        if config_extra:
            cfg.update(config_extra)
        rt = StandaloneExecutionRuntime(cfg, base_dir=ROOT, force_mock=force_mock)
        self.addCleanup(rt.close)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", _persist=False)
        return rt, session.project_id

    def _dispatch_boot(self, rt, project=PROJECT):
        snap = rt.get_snapshot(project)
        return rt.apply_command(
            project, "dispatch",
            {
                "spec_version": snap["spec_version"],
                "group_id": BOOT,
                "plan_revision": snap["plan"]["revision_seq"],
                "command_id": str(uuid4()),
            },
            allow_live=False,
        )

    def _mutate_plan(self, rt, project, mutate):
        with rt._lock:
            session, _bundle = rt._require_project(project)
            key = (session.project_id, session.spec_version)
            with closing(rt.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = rt.service._load(db, key)
                mutate(plan)
                rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(project)
        return rt.get_snapshot(project)

    def _seed_waiting_item(self, rt, project=PROJECT, *, task_id=TASK,
                           block_id="BLK-001", kind="convergence_gate",
                           reason="连续返工未收敛，请人工裁决",
                           feedback=None, checks=None, last_ai_error=None):
        def _mut(plan):
            grp = plan["dispatched"][BOOT]
            item = grp["items"][task_id]
            item["state"] = "WAITING_DISPOSITION"
            item["claim"] = None
            item["blocking"] = {
                "block_id": block_id,
                "task_id": task_id,
                "kind": kind,
                "verdict": "REJECT",
                "level": 3,
                "round": 2,
                "round_rejects": 4,
                "reason": reason,
                "task_blocked": True,
                "blocked_since": "2026-12-29T00:00:00Z",
                "gate": {"gate": "same_fingerprint", "threshold": 2},
                "affected_items": [task_id],
                "affected_tasks": [],
                "affected_groups": [BOOT],
            }
            if feedback is not None:
                item["feedback"] = list(feedback)
            if checks is not None:
                item["versions"] = [{
                    "version": 2,
                    "sha256": "a" * 64,
                    "checks": checks,
                    "files": [{"path": "game/src/main.js", "sha256": "b" * 64,
                               "text": "console.log(1);\n"}],
                    "created_at": "2026-12-29T00:00:00Z",
                    "producer": "test",
                    "verification_mode": "mock",
                }]
            if last_ai_error is not None:
                item["last_ai_error"] = last_ai_error
            item["state_revision"] = int(item.get("state_revision") or 0) + 1
            grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
        return self._mutate_plan(rt, project, _mut)

    def _retryround_body(self, snap, *, reason="用户确认发起新一轮重做",
                         guidance=None, override_model=None, block_id="BLK-001",
                         task_id=TASK, group_id=BOOT):
        grp = snap["groups"][group_id]
        item = grp["items"][task_id]
        body = {
            "spec_version": snap["spec_version"],
            "group_id": group_id,
            "authorization_id": grp["manifest"]["authorization_id"],
            "task_id": task_id,
            "expected_revision": grp["state_revision"],
            "block_id": block_id,
            "reason": reason,
            "command_id": str(uuid4()),
        }
        if guidance is not None:
            body["guidance"] = guidance
        if override_model is not None:
            body["override_model"] = override_model
        return body


class LightSnapshotBlockingAndLiveStatusTest(_RuntimeFixture):
    def test_light_snapshot_exposes_blocking_and_live_status_diagnostic_summary(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        checks = [
            {
                "check_id": "SYS.L1.v1",
                "result": "FAIL",
                "detail": "共享编排 L1 确定性检查",
                "evidence": {
                    "passed": False,
                    "failed_checks": ["SC-02: 期望 door_open=true，实际=false"],
                    "details": {
                        "sys_replay": {
                            "run_mode": "REAL",
                            "per_scenario_results": [{
                                "scenario_id": "SC-02",
                                "covers": ["AC-1"],
                                "passed": False,
                                "errors": ["SC-02: 期望 door_open=true，实际=false"],
                            }],
                            "errors": ["SC-02: 期望 door_open=true，实际=false"],
                            "run_log": "replay log ...",
                        },
                    },
                    "check_records": [],
                },
            },
        ]
        snap = self._seed_waiting_item(
            rt, project,
            feedback=["旧失败体检：规则缺失"],
            checks=checks,
        )
        session, bundle = rt._require_project(project)
        light = rt.service.snapshot(session, bundle, include_heavy=False)
        light_item = light["groups"][BOOT]["items"][TASK]
        blocking = light_item.get("blocking")
        self.assertIsInstance(blocking, dict)
        self.assertEqual(blocking["block_id"], "BLK-001")
        self.assertEqual(blocking["kind"], "convergence_gate")
        self.assertEqual(blocking["reason"], "连续返工未收敛，请人工裁决")
        self.assertEqual(blocking["gate"], {"gate": "same_fingerprint", "threshold": 2})
        self.assertEqual(blocking["round"], 2)
        self.assertEqual(blocking["blocked_since"], "2026-12-29T00:00:00Z")
        self.assertEqual(light_item.get("autorun_retry_count"), 0)

        status, data, _raw = _http_request(
            rt, "GET", f"/api/projects/{project}/live-status",
        )
        self.assertEqual(status, 200, data)
        entries = [e for e in data["waiting_dispositions"] if e["task_id"] == TASK]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["disposition_kind"], "waiting_disposition")
        self.assertEqual(entry["block_id"], "BLK-001")
        self.assertEqual(entry["kind"], "convergence_gate")
        self.assertEqual(entry["reason"], "连续返工未收敛，请人工裁决")
        summary = entry["diagnostic_summary"]
        self.assertEqual(summary["category"], "scenario_replay")
        self.assertTrue(summary["headline_zh"])
        self.assertTrue(summary["recommended_action"])
        self.assertTrue(1 <= len(summary["failed_highlights"]) <= 3)
        self.assertTrue(any("SC-02" in h for h in summary["failed_highlights"]))

        # Full vs light live-status must remain byte-semantically identical.
        full_snap = rt.get_snapshot(project)
        full_rt = SimpleNamespace(
            service=rt.service,
            guard=rt.guard,
            get_snapshot=lambda _pid: full_snap,
            active_autoruns_for=lambda _pid: [],
        )
        light_rt = SimpleNamespace(
            service=rt.service,
            guard=rt.guard,
            get_live_status_snapshot=lambda _pid: light,
            active_autoruns_for=lambda _pid: [],
        )
        full_status, full_data, _ = _http_request(
            full_rt, "GET", f"/api/projects/{project}/live-status",
        )
        light_status, light_data, _ = _http_request(
            light_rt, "GET", f"/api/projects/{project}/live-status",
        )
        self.assertEqual((full_status, light_status), (200, 200))
        self.assertEqual(full_data, light_data)

    def test_live_status_includes_legacy_retry_exhausted_with_summary(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)

        def _mut(plan):
            grp = plan["dispatched"][BOOT]
            item = grp["items"][TASK]
            item["state"] = "SCREEN_REJECTED"
            item["claim"] = None
            item["autorun_retry_count"] = 5
            item["machine_failure_streak"] = 0
            item["feedback"] = ["旧失败"]
            item["last_ai_error"] = {
                "error_code": "ERR_EXEC_AI_PROVIDER",
                "message": "模型调用失败：429 限流，输出截断",
                "model": "qwen3.8-max",
                "details": {"reason": "output_truncated", "model": "qwen3.8-max"},
            }
            item["state_revision"] = int(item.get("state_revision") or 0) + 1
            grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
        self._mutate_plan(rt, project, _mut)

        status, data, _raw = _http_request(
            rt, "GET", f"/api/projects/{project}/live-status",
        )
        self.assertEqual(status, 200, data)
        entries = [e for e in data["waiting_dispositions"] if e["task_id"] == TASK]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["disposition_kind"], "retry_exhausted")
        self.assertEqual(entry["kind"], "retry_exhausted")
        summary = entry["diagnostic_summary"]
        self.assertEqual(summary["category"], "model_or_format")
        self.assertTrue(any("模型调用失败" in h or "429" in h or "截断" in h
                            for h in summary["failed_highlights"]))

    def test_live_status_includes_queued_and_rejected_by_god_retry_exhausted(self) -> None:
        for state in ("QUEUED", "REJECTED_BY_GOD"):
            with self.subTest(state=state):
                rt, project = self._runtime()
                self._dispatch_boot(rt)

                def _mut(plan, target_state=state):
                    grp = plan["dispatched"][BOOT]
                    item = grp["items"][TASK]
                    item["state"] = target_state
                    item["claim"] = None
                    item["autorun_retry_count"] = 5
                    item["machine_failure_streak"] = 0
                    item["last_ai_error"] = {
                        "error_code": "ERR_EXEC_AI_PROVIDER",
                        "message": "模型调用超时 120s",
                        "model": "qwen3.8-max",
                        "retryable": True,
                        "verdict": "REJECT",
                        "details": {"reason": "timeout", "model": "qwen3.8-max"},
                    }
                    item["state_revision"] = int(item.get("state_revision") or 0) + 1
                    grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
                self._mutate_plan(rt, project, _mut)

                status, data, _raw = _http_request(
                    rt, "GET", f"/api/projects/{project}/live-status",
                )
                self.assertEqual(status, 200, data)
                entries = [e for e in data["waiting_dispositions"] if e["task_id"] == TASK]
                self.assertEqual(len(entries), 1)
                entry = entries[0]
                self.assertEqual(entry["disposition_kind"], "retry_exhausted")
                self.assertEqual(entry["kind"], "retry_exhausted")
                self.assertEqual(entry["diagnostic_summary"]["category"], "model_or_format")

                session, bundle = rt._require_project(project)
                light = rt.service.snapshot(session, bundle, include_heavy=False)
                light_item = light["groups"][BOOT]["items"][TASK]
                self.assertTrue(light_item["last_ai_error"]["retryable"])
                full = rt.get_snapshot(project)
                full_rt = SimpleNamespace(
                    service=rt.service, guard=rt.guard,
                    get_snapshot=lambda _pid: full,
                    active_autoruns_for=lambda _pid: [],
                )
                light_rt = SimpleNamespace(
                    service=rt.service, guard=rt.guard,
                    get_live_status_snapshot=lambda _pid: light,
                    active_autoruns_for=lambda _pid: [],
                )
                fs, full_data, _ = _http_request(
                    full_rt, "GET", f"/api/projects/{project}/live-status",
                )
                ls, light_data, _ = _http_request(
                    light_rt, "GET", f"/api/projects/{project}/live-status",
                )
                self.assertEqual((fs, ls), (200, 200))
                self.assertEqual(full_data, light_data)


class DispositionGuidanceAndOverrideTest(_RuntimeFixture):
    def test_retryround_guidance_preserves_existing_feedback_and_validates(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(
            rt, project,
            feedback=["旧失败明细：SYS.L1 断言失败", "旧 QA finding"],
        )
        # Invalid guidance types / >2000 chars must reject without changing state.
        grp_before = snap["groups"][BOOT]
        for bad in (123, ["x"], {"a": 1}, "x" * 2001):
            body = self._retryround_body(snap, guidance=bad)
            with self.assertRaises(OrchestratorError) as raised:
                rt.apply_command(project, "retryround", body, allow_live=False)
            self.assertEqual(raised.exception.code, "ERR_EXEC_CONFLICT")
        after_bad = rt.get_snapshot(project)["groups"][BOOT]
        self.assertEqual(after_bad["state_revision"], grp_before["state_revision"])
        self.assertEqual(after_bad["items"][TASK]["state"], "WAITING_DISPOSITION")
        self.assertFalse(after_bad["items"][TASK]["blocking"].get("resolved_at"))
        self.assertNotIn("next_round_model_override", after_bad["items"][TASK])

        out = rt.apply_command(
            project, "retryround",
            self._retryround_body(
                snap,
                reason="用户确认发起新一轮重做",
                guidance="  请先修正主流程规则再跑验收场景  ",
            ),
            allow_live=False,
        )
        item = out["groups"][BOOT]["items"][TASK]
        self.assertEqual(item["state"], "REJECTED_BY_GOD")
        self.assertEqual(
            item["blocking"]["disposition_guidance"],
            "请先修正主流程规则再跑验收场景",
        )
        self.assertEqual(item["feedback"], [
            "旧失败明细：SYS.L1 断言失败",
            "旧 QA finding",
            "[人工补充指导] 请先修正主流程规则再跑验收场景",
        ])
        self.assertNotIn("用户确认发起新一轮重做", item["feedback"])

    def test_retryround_reason_compatibility_when_no_guidance(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(rt, project, feedback=["旧失败明细"])
        # Non-default reason is prefixed while preserving prior failure details.
        out = rt.apply_command(
            project, "retryround",
            self._retryround_body(snap, reason="修复主流程缺陷后重做"),
            allow_live=False,
        )
        item = out["groups"][BOOT]["items"][TASK]
        self.assertEqual(item["feedback"], ["修复主流程缺陷后重做", "旧失败明细"])
        self.assertEqual(item["blocking"]["disposition_guidance"], "")

        # Default placeholder audit reason must not wipe prior failure feedback.
        rt2, project2 = self._runtime()
        self._dispatch_boot(rt2)
        snap2 = self._seed_waiting_item(rt2, project2, feedback=["旧失败体检明细"])
        out2 = rt2.apply_command(
            project2, "retryround",
            self._retryround_body(snap2, reason="用户确认发起新一轮重做"),
            allow_live=False,
        )
        item2 = out2["groups"][BOOT]["items"][TASK]
        self.assertEqual(item2["feedback"], ["旧失败体检明细"])

    def test_retryround_empty_reason_still_conflict_409(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(rt, project)
        body = self._retryround_body(snap, reason="  ")
        status, data, _raw = _http_request(
            rt, "POST", f"/api/projects/{project}/execution/retryround", body,
        )
        self.assertEqual(status, 409, data)
        self.assertEqual(data.get("error_code"), "ERR_EXEC_CONFLICT")

    def test_literal_execution_action_route_accepts_retryround(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(rt, project)
        body = self._retryround_body(
            snap, reason="用户确认发起新一轮重做", guidance="测试 action 别名",
        )
        body["action"] = "retryround"
        status, data, _raw = _http_request(
            rt, "POST", f"/api/projects/{project}/execution/action", body,
        )
        self.assertEqual(status, 200, data)
        item = data["groups"][BOOT]["items"][TASK]
        self.assertEqual(item["state"], "REJECTED_BY_GOD")
        self.assertIn("[人工补充指导] 测试 action 别名", item["feedback"])

    def test_execution_action_abandongroup_and_item_id_alias(self) -> None:
        # 1) abandongroup via /execution/action with item_id only.
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(rt, project)
        grp = snap["groups"][BOOT]
        item = grp["items"][TASK]
        body = {
            "spec_version": snap["spec_version"],
            "group_id": BOOT,
            "authorization_id": grp["manifest"]["authorization_id"],
            "expected_revision": grp["state_revision"],
            "block_id": item["blocking"]["block_id"],
            "reason": "确认放弃本组",
            "item_id": TASK,
            "action": "abandongroup",
            "command_id": str(uuid4()),
        }
        status, data, _raw = _http_request(
            rt, "POST", f"/api/projects/{project}/execution/action", body,
        )
        self.assertEqual(status, 200, data)
        abandoned = data["groups"][BOOT]["items"][TASK]
        self.assertEqual(abandoned["state"], "ABANDONED")
        self.assertEqual(data["groups"][BOOT]["abandoned"]["task_id"], TASK)

        # 2) item_id-only retryround via generic /execution/<action> route.
        rt2, project2 = self._runtime()
        self._dispatch_boot(rt2)
        snap2 = self._seed_waiting_item(rt2, project2)
        body2 = self._retryround_body(snap2, guidance="仅传 item_id 的 retryround")
        body2.pop("task_id", None)
        body2["item_id"] = TASK
        status2, data2, _raw2 = _http_request(
            rt2, "POST", f"/api/projects/{project2}/execution/retryround", body2,
        )
        self.assertEqual(status2, 200, data2)
        item2 = data2["groups"][BOOT]["items"][TASK]
        self.assertEqual(item2["state"], "REJECTED_BY_GOD")
        self.assertIn("[人工补充指导] 仅传 item_id 的 retryround", item2["feedback"])

        # 3) item_id-only reset_autorun_retries via /execution/action.
        rt3, project3 = self._runtime()
        self._dispatch_boot(rt3)
        snap3 = self._seed_waiting_item(
            rt3, project3, kind="retry_exhausted", reason="自动重试耗尽挂起",
        )

        def _mut(plan):
            grp3 = plan["dispatched"][BOOT]
            it3 = grp3["items"][TASK]
            it3["autorun_retry_count"] = 3
            it3["machine_failure_streak"] = 1
            it3["state_revision"] = int(it3.get("state_revision") or 0) + 1
            grp3["state_revision"] = int(grp3.get("state_revision") or 0) + 1
        snap3 = self._mutate_plan(rt3, project3, _mut)
        grp3 = snap3["groups"][BOOT]
        body3 = {
            "spec_version": snap3["spec_version"],
            "group_id": BOOT,
            "authorization_id": grp3["manifest"]["authorization_id"],
            "expected_revision": grp3["state_revision"],
            "reason": "仅传 item_id 的重置",
            "item_id": TASK,
            "action": "reset_autorun_retries",
            "command_id": str(uuid4()),
        }
        status3, data3, _raw3 = _http_request(
            rt3, "POST", f"/api/projects/{project3}/execution/action", body3,
        )
        self.assertEqual(status3, 200, data3)
        item3 = data3["groups"][BOOT]["items"][TASK]
        self.assertEqual(item3["state"], "QUEUED")
        self.assertEqual(item3["autorun_retry_count"], 0)

    def test_reset_autorun_retries_guidance_and_validation(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(
            rt, project,
            kind="retry_exhausted",
            reason="自动重试耗尽挂起",
            feedback=["旧失败体检反馈"],
        )

        def _mut(plan):
            grp = plan["dispatched"][BOOT]
            item = grp["items"][TASK]
            item["autorun_retry_count"] = 3
            item["machine_failure_streak"] = 2
            item["state_revision"] = int(item.get("state_revision") or 0) + 1
            grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
        snap = self._mutate_plan(rt, project, _mut)
        grp = snap["groups"][BOOT]
        item_before = grp["items"][TASK]
        # Invalid guidance rejected before any state/counter mutation.
        bad_body = {
            "spec_version": snap["spec_version"],
            "group_id": BOOT,
            "authorization_id": grp["manifest"]["authorization_id"],
            "task_id": TASK,
            "expected_revision": grp["state_revision"],
            "reason": "人工重置",
            "guidance": "x" * 2001,
            "command_id": str(uuid4()),
        }
        with self.assertRaises(OrchestratorError) as raised:
            rt.apply_command(project, "reset_autorun_retries", bad_body, allow_live=False)
        self.assertEqual(raised.exception.code, "ERR_EXEC_CONFLICT")
        after_bad = rt.get_snapshot(project)["groups"][BOOT]["items"][TASK]
        self.assertEqual(after_bad["state"], "WAITING_DISPOSITION")
        self.assertEqual(after_bad["autorun_retry_count"], 3)

        # Valid reset with guidance + override (kimi is healthy & independent).
        pool_path = _pool_file(self.tmp)
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}, clear=False):
            rt.ai_settings(project, {
                "revision": rt.ai_settings(project)["revision"],
                "roster": _roster_payload(),
            })
            snap = rt.get_snapshot(project)
            grp = snap["groups"][BOOT]
            body = {
                "spec_version": snap["spec_version"],
                "group_id": BOOT,
                "authorization_id": grp["manifest"]["authorization_id"],
                "task_id": TASK,
                "expected_revision": grp["state_revision"],
                "reason": "人工排查完成，重置重试",
                "guidance": "请先修主流程",
                "override_model": "magpie::auto/kimi-k3",
                "command_id": str(uuid4()),
            }
            out = rt.apply_command(project, "reset_autorun_retries", body, allow_live=False)
        item = out["groups"][BOOT]["items"][TASK]
        self.assertEqual(item["state"], "QUEUED")
        self.assertNotIn("blocking", item)
        self.assertEqual(item["autorun_retry_count"], 0)
        self.assertEqual(item["machine_failure_streak"], 0)
        self.assertIn("旧失败体检反馈", item["feedback"])
        self.assertIn("[人工补充指导] 请先修主流程", item["feedback"])
        self.assertEqual(item["next_round_model_override"], "magpie::auto/kimi-k3")
        record = item["autorun_retry_resets"][-1]
        self.assertEqual(record["guidance"], "请先修主流程")
        self.assertEqual(record["disposition_guidance"], "请先修主流程")
        self.assertEqual(record["override_model"], "magpie::auto/kimi-k3")
        events = rt.list_events(project)
        reset_events = [e for e in events if e.get("event_type") == "autorun_retries_reset"]
        self.assertTrue(reset_events)
        self.assertEqual(reset_events[-1]["payload"].get("guidance"), "请先修主流程")


class ModelOptionsAndOverrideTest(_RuntimeFixture):
    def _prepare_live_options(self, rt, project):
        snap = self._seed_waiting_item(rt, project)
        cur = rt.ai_settings(project)
        rt.ai_settings(project, {"revision": cur["revision"], "roster": _roster_payload()})
        rt.service.force_mock = False
        return rt.get_snapshot(project)

    def test_model_options_filters_same_source_family_and_unhealthy(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._prepare_live_options(rt, project)
        pool_path = _pool_file(self.tmp)
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}, clear=False):
            status, data, _raw = _http_request(
                rt, "GET", f"/api/projects/{project}/items/{TASK}/model-options",
            )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertTrue(data["available"])
        self.assertEqual(data["discipline"], "tech")
        self.assertEqual(data["current_model"], "qwen3.8-max")
        option_ids = [opt["model_id"] for opt in data["options"]]
        self.assertEqual(option_ids, ["magpie::auto/kimi-k3"])
        opt = data["options"][0]
        self.assertEqual(set(opt.keys()), {
            "model_id", "provider", "label", "family", "is_recommended",
        })
        self.assertEqual(opt["family"], "kimi")
        self.assertTrue(opt["is_recommended"])
        dumped = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("api_key", dumped)

    def test_model_options_mock_mode_and_empty_pool_honest_unavailable(self) -> None:
        rt, project = self._runtime(force_mock=True)
        self._dispatch_boot(rt)
        self._seed_waiting_item(rt, project)
        pool_path = _pool_file(self.tmp)
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}, clear=False):
            status, data, _raw = _http_request(
                rt, "GET", f"/api/projects/{project}/items/{TASK}/model-options",
            )
        self.assertEqual(status, 200, data)
        self.assertFalse(data["available"])
        self.assertTrue(data["reason"])
        self.assertEqual(data["options"], [])

        # Live mode but no healthy independent candidate in pool -> available false.
        rt2, project2 = self._runtime()
        self._dispatch_boot(rt2)
        self._prepare_live_options(rt2, project2)
        empty_pool = self.tmp / "empty_pool.json"
        empty_pool.write_text(json.dumps({
            "strategy": "free_diverse",
            "models": [
                _pool_entry("magpie::auto/glm-5.4", "auto/glm-5.4"),
                _pool_entry("magpie::auto/minimax-m4", "auto/minimax-m4", probe_status="fail"),
            ],
        }), encoding="utf-8")
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(empty_pool)}, clear=False):
            status2, data2, _raw2 = _http_request(
                rt2, "GET", f"/api/projects/{project2}/items/{TASK}/model-options",
            )
        self.assertEqual(status2, 200, data2)
        self.assertFalse(data2["available"])
        self.assertTrue(data2["reason"])
        self.assertEqual(data2["options"], [])

    def test_override_model_independence_hard_reject_and_valid_storage(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(rt, project)
        pool_path = _pool_file(self.tmp)
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}, clear=False):
            cur = rt.ai_settings(project)
            rt.ai_settings(project, {"revision": cur["revision"], "roster": _roster_payload()})
            for bad_id in (
                "magpie::auto/glm-5.4",          # same provider+model as reviewer
                "magpie::auto/glm-5.3",          # same family as reviewer
                "magpie::auto/deepseek-v4.1-flash",  # same as total_qa
                "magpie::auto/deepseek-v4.2",    # same family as total_qa
                "magpie::auto/minimax-m4",       # unprobed
                "magpie::auto/qwen3.8-max",      # disabled
                "magpie::auto/not-in-pool",      # not whitelisted
            ):
                with self.assertRaises(OrchestratorError) as raised:
                    rt.apply_command(
                        project, "retryround",
                        self._retryround_body(snap, override_model=bad_id),
                        allow_live=False,
                    )
                self.assertEqual(raised.exception.code, "ERR_EXEC_CONFLICT", bad_id)
            after_bad = rt.get_snapshot(project)["groups"][BOOT]["items"][TASK]
            self.assertEqual(after_bad["state"], "WAITING_DISPOSITION")
            self.assertFalse(after_bad["blocking"].get("resolved_at"))
            self.assertNotIn("next_round_model_override", after_bad)

            # Non-string / overlong override rejected as conflict.
            for bad_val in (123, ["magpie::auto/kimi-k3"], "x" * 300):
                with self.assertRaises(OrchestratorError) as raised:
                    rt.apply_command(
                        project, "retryround",
                        self._retryround_body(snap, override_model=bad_val),
                        allow_live=False,
                    )
                self.assertEqual(raised.exception.code, "ERR_EXEC_CONFLICT")
            after_bad2 = rt.get_snapshot(project)["groups"][BOOT]["items"][TASK]
            self.assertEqual(after_bad2["state"], "WAITING_DISPOSITION")
            self.assertNotIn("next_round_model_override", after_bad2)

            snap = rt.get_snapshot(project)
            out = rt.apply_command(
                project, "retryround",
                self._retryround_body(
                    snap,
                    guidance="换用 Kimi 试一轮",
                    override_model="magpie::auto/kimi-k3",
                ),
                allow_live=False,
            )
        item = out["groups"][BOOT]["items"][TASK]
        self.assertEqual(item["state"], "REJECTED_BY_GOD")
        self.assertEqual(item["next_round_model_override"], "magpie::auto/kimi-k3")
        self.assertEqual(item["blocking"]["override_model"], "magpie::auto/kimi-k3")
        self.assertNotIn("api_key", json.dumps(out, ensure_ascii=False))

    def test_override_model_popped_once_on_submit_and_audited(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        snap = self._seed_waiting_item(rt, project)
        pool_path = _pool_file(self.tmp)
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}, clear=False):
            cur = rt.ai_settings(project)
            rt.ai_settings(project, {"revision": cur["revision"], "roster": _roster_payload()})
            snap = rt.get_snapshot(project)
            out = rt.apply_command(
                project, "retryround",
                self._retryround_body(snap, override_model="magpie::auto/kimi-k3"),
                allow_live=False,
            )
            grp = out["groups"][BOOT]
            item = grp["items"][TASK]
            self.assertEqual(item["next_round_model_override"], "magpie::auto/kimi-k3")
            # claim then mock submit (force_mock runtime uses deterministic mock path).
            claimed = rt.apply_command(
                project, "claim",
                {
                    "spec_version": snap["spec_version"],
                    "group_id": BOOT,
                    "authorization_id": grp["manifest"]["authorization_id"],
                    "task_id": TASK,
                    "expected_revision": item["state_revision"],
                    "command_id": str(uuid4()),
                },
                allow_live=False,
            )
            claimed_item = claimed["groups"][BOOT]["items"][TASK]
            self.assertEqual(claimed_item["state"], "EXECUTING")
            with closing(rt.service._connect()) as db:
                row = db.execute(
                    "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                    (project, SPEC),
                ).fetchone()
                plan_obj = json.loads(row[0])
            raw_item = plan_obj["dispatched"][BOOT]["items"][TASK]
            submit_body = {
                "spec_version": snap["spec_version"],
                "group_id": BOOT,
                "authorization_id": grp["manifest"]["authorization_id"],
                "task_id": TASK,
                "expected_revision": claimed_item["state_revision"],
                "generation": raw_item["claim"]["generation"],
                "claim_token": raw_item["claim"]["token"],
                "command_id": str(uuid4()),
            }
            submitted = rt.apply_command(project, "submit", submit_body, allow_live=False)
        after = submitted["groups"][BOOT]["items"][TASK]
        self.assertNotIn("next_round_model_override", after)
        self.assertEqual(after["artifact"].get("model_override", {}).get("model_id"),
                         "magpie::auto/kimi-k3")
        events = rt.list_events(project)
        override_events = [e for e in events if e.get("event_type") == "model_override_applied"]
        self.assertTrue(override_events)
        self.assertEqual(override_events[-1]["payload"]["task_id"], TASK)
        self.assertEqual(override_events[-1]["payload"]["model_id"], "magpie::auto/kimi-k3")

    def test_run_prepared_applies_override_agent_in_memory_and_skips_escalation(self) -> None:
        pool_path = _pool_file(self.tmp)
        roster = Roster.model_validate(_roster_payload())
        item = {
            "task_id": TASK,
            "task_id": TASK,
            "discipline": "system",
            "next_round_model_override": "magpie::auto/kimi-k3",
            "machine_gap_count": 5,
            "god_reject_count": 5,
            "versions": [],
        }
        captured = {}

        def fake_produce(session, bundle, group, it, budget, *, agent=None, reviewer=None,
                         calls=None, review_lock=None):
            captured["agent"] = agent
            captured["reviewer"] = reviewer
            captured["roster_before"] = roster.model_dump(mode="json")
            return {"version": 1, "children": []}

        prepared = {
            "roster": roster,
            "item": item,
            "group": {"group_id": BOOT, "dispatch_ai": {"assignments": {}}},
            "budget": {},
            "input_sha256": "x" * 64,
            "state_root": str(self.tmp / "state"),
        }
        runner = ExecutionAiRunner(BudgetGuard())
        calls = SimpleNamespace(roster=None)
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}, clear=False):
            result = runner.run_prepared(
                fake_produce,
                SimpleNamespace(project_id=PROJECT),
                None,
                "submit",
                prepared,
                calls,
            )
        self.assertEqual(captured["agent"].model, "auto/kimi-k3")
        self.assertEqual(captured["agent"].provider, "magpie")
        self.assertEqual(captured["agent"].fallback_model, "")
        self.assertEqual(result["artifact"]["model_override"]["model_id"],
                         "magpie::auto/kimi-k3")
        self.assertEqual(roster.model_dump(mode="json"), captured["roster_before"])
        self.assertIsNone(result["model_escalation"])

    def test_run_prepared_uses_default_execution_plane_pool_without_env(self) -> None:
        base = self.tmp / "runtime_repo"
        sr = base / ".execution_plane"
        sr.mkdir(parents=True)
        _write_pool_at(base / ".deliberation" / "_model_pool.json")
        roster = Roster.model_validate(_roster_payload())
        item = {
            "task_id": TASK,
            "discipline": "system",
            "next_round_model_override": "magpie::auto/kimi-k3",
            "machine_gap_count": 5,
            "god_reject_count": 5,
            "versions": [],
        }
        captured = {}

        def fake_produce(session, bundle, group, it, budget, *, agent=None, reviewer=None,
                         calls=None, review_lock=None):
            captured["agent"] = agent
            return {"version": 1, "children": []}

        prepared = {
            "roster": roster,
            "item": item,
            "group": {"group_id": BOOT, "dispatch_ai": {"assignments": {}}},
            "budget": {},
            "input_sha256": "y" * 64,
            "state_root": str(sr),
        }
        runner = ExecutionAiRunner(BudgetGuard())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_MODEL_POOL_PATH", None)
            result = runner.run_prepared(
                fake_produce,
                SimpleNamespace(project_id=PROJECT),
                None,
                "submit",
                prepared,
                SimpleNamespace(roster=None),
            )
        self.assertEqual(captured["agent"].model, "auto/kimi-k3")
        self.assertEqual(result["artifact"]["model_override"]["model_id"],
                         "magpie::auto/kimi-k3")


class ModelPoolPathResolutionNoEnvTest(_RuntimeFixture):
    def test_default_execution_plane_layout_loads_base_deliberation_pool_without_env(self) -> None:
        from execution_plane._service_review import (
            build_model_options_payload,
            load_local_model_pool_entries,
        )

        base = self.tmp / "repo"
        sr = base / ".execution_plane"
        sr.mkdir(parents=True)
        _write_pool_at(base / ".deliberation" / "_model_pool.json")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_MODEL_POOL_PATH", None)
            entries = load_local_model_pool_entries(state_root=sr, base_dir=base)
        self.assertEqual([e.get("id") for e in entries], ["magpie::auto/kimi-k3"])
        payload = build_model_options_payload(
            Roster.model_validate(_roster_payload()),
            "system", "qwen3.8-max",
            mock_mode=False, pool_entries=entries,
        )
        self.assertTrue(payload["available"], payload)
        self.assertEqual(payload["options"][0]["model_id"], "magpie::auto/kimi-k3")

    def test_runtime_root_sibling_layout_loads_deliberation_state_pool_without_env(self) -> None:
        from execution_plane._service_review import load_local_model_pool_entries

        rt_dir = self.tmp / "runtime_root"
        sr = rt_dir / "execution" / "state"
        sr.mkdir(parents=True)
        _write_pool_at(rt_dir / "deliberation" / "state" / "_model_pool.json")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_MODEL_POOL_PATH", None)
            entries = load_local_model_pool_entries(state_root=sr, base_dir=rt_dir)
            entries_no_base = load_local_model_pool_entries(state_root=sr)
        self.assertEqual([e.get("id") for e in entries], ["magpie::auto/kimi-k3"])
        self.assertEqual([e.get("id") for e in entries_no_base], ["magpie::auto/kimi-k3"])

    def test_isolated_temp_root_returns_empty_without_env_but_own_pool_wins(self) -> None:
        from execution_plane._service_review import load_local_model_pool_entries

        iso = self.tmp / "random_isolated_xyz" / "nested_state"
        iso.mkdir(parents=True)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_MODEL_POOL_PATH", None)
            self.assertEqual(
                load_local_model_pool_entries(state_root=iso, base_dir=self.tmp / "repo"),
                [],
            )
            self.assertEqual(load_local_model_pool_entries(state_root=iso), [])
            # Explicit state-root pool file still loads.
            _write_pool_at(iso / "_model_pool.json")
            entries = load_local_model_pool_entries(state_root=iso)
        self.assertEqual([e.get("id") for e in entries], ["magpie::auto/kimi-k3"])

    def test_explicit_env_override_has_highest_priority(self) -> None:
        from execution_plane._service_review import load_local_model_pool_entries

        base = self.tmp / "repo_env"
        sr = base / ".execution_plane"
        sr.mkdir(parents=True)
        _write_pool_at(base / ".deliberation" / "_model_pool.json")
        env_pool = _write_pool_at(self.tmp / "custom_env_pool.json")
        data = json.loads(env_pool.read_text(encoding="utf-8"))
        data["models"] = [_pool_entry("magpie::auto/minimax-m4", "auto/minimax-m4")]
        env_pool.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(env_pool)}, clear=False):
            entries = load_local_model_pool_entries(state_root=sr, base_dir=base)
        self.assertEqual([e.get("id") for e in entries], ["magpie::auto/minimax-m4"])
        missing = self.tmp / "missing_env_pool.json"
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(missing)}, clear=False):
            self.assertEqual(
                load_local_model_pool_entries(state_root=sr, base_dir=base), [],
            )


class FullSnapshotDiagnosticSummaryTest(_RuntimeFixture):
    def test_full_snapshot_carries_five_diagnostic_categories_and_override(self) -> None:
        scenario_checks = [{
            "check_id": "SYS.SCENARIO.REPLAY", "result": "FAIL",
            "detail": "场景回放失败",
            "evidence": {
                "run_mode": "REAL",
                "per_scenario_results": [{
                    "scenario_id": "SC-01", "passed": False,
                    "errors": ["SC-01: 期望 x 实际 y"],
                }],
                "errors": ["SC-01: 期望 x 实际 y"],
            },
        }]
        contract_checks = [{
            "check_id": "INTEG.RUNTIME.STATIC.v1", "result": "FAIL",
            "detail": "联调静态门失败",
            "evidence": {
                "violations": [{"reason": "path_out_of_scope", "path": "game/src/x.js"}],
                "warnings": [],
            },
        }]
        repair_checks = [{
            "check_id": "REPAIR.PATCH.v1", "result": "FAIL",
            "detail": "受限修复未完成",
            "evidence": {
                "outcome": "escalated",
                "stop_reason": "repair_limit_reached",
                "last_detail": "patch too large",
            },
        }]
        model_error = {
            "error_code": "ERR_EXEC_AI_PROVIDER",
            "message": "模型调用失败：输出截断",
            "model": "qwen3.8-max",
            "retryable": True,
            "verdict": "REJECT",
            "details": {"reason": "output_truncated", "model": "qwen3.8-max"},
        }
        cases = [
            ("scenario_replay", {"checks": scenario_checks}),
            ("model_or_format", {"last_ai_error": model_error}),
            ("contract_or_scope", {"checks": contract_checks}),
            ("repair_exhausted", {"checks": repair_checks}),
            ("other", {"reason": "等待负责人确认后续处理"}),
        ]
        for expected, seed_kwargs in cases:
            with self.subTest(category=expected):
                rt, project = self._runtime()
                self._dispatch_boot(rt)
                self._seed_waiting_item(rt, project, **seed_kwargs)
                self._mutate_plan(
                    rt, project,
                    lambda plan: plan["dispatched"][BOOT]["items"][TASK].__setitem__(
                        "next_round_model_override", "magpie::auto/kimi-k3",
                    ),
                )
                full = rt.get_snapshot(project)
                item = full["groups"][BOOT]["items"][TASK]
                self.assertIn("diagnostic_summary", item)
                self.assertEqual(item["diagnostic_summary"]["category"], expected)
                self.assertEqual(
                    item["next_round_model_override"], "magpie::auto/kimi-k3",
                )
                self.assertNotIn("api_key", json.dumps(item, ensure_ascii=False))
                session, bundle = rt._require_project(project)
                light_item = rt.service.snapshot(
                    session, bundle, include_heavy=False,
                )["groups"][BOOT]["items"][TASK]
                self.assertEqual(
                    light_item.get("diagnostic_summary"), item["diagnostic_summary"],
                )

    def test_full_snapshot_retry_exhausted_state_carries_diagnostic_summary(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)

        def _mut(plan):
            grp = plan["dispatched"][BOOT]
            item = grp["items"][TASK]
            item["state"] = "QUEUED"
            item["claim"] = None
            item["autorun_retry_count"] = 5
            item["last_ai_error"] = {
                "error_code": "ERR_EXEC_AI_PROVIDER",
                "message": "模型调用超时 120s",
                "model": "qwen3.8-max",
                "retryable": True,
                "verdict": "REJECT",
                "details": {"reason": "timeout", "model": "qwen3.8-max"},
            }
            item["next_round_model_override"] = "magpie::auto/kimi-k3"
            item["state_revision"] = int(item.get("state_revision") or 0) + 1
            grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
        self._mutate_plan(rt, project, _mut)
        item = rt.get_snapshot(project)["groups"][BOOT]["items"][TASK]
        self.assertIn("diagnostic_summary", item)
        self.assertEqual(item["diagnostic_summary"]["category"], "model_or_format")
        self.assertEqual(item["next_round_model_override"], "magpie::auto/kimi-k3")
        self.assertNotIn("api_key", json.dumps(item, ensure_ascii=False))


class DiagnosticEndpointTest(_RuntimeFixture):
    def test_diagnostic_recursive_scrub_and_zero_business_side_effects(self) -> None:
        rt, project = self._runtime()
        self._dispatch_boot(rt)
        checks = [
            {
                "check_id": "SYS.L1.v1",
                "result": "FAIL",
                "detail": "模型密钥 sk-live-SECRET-1234567890abcdef 泄漏测试",
                "evidence": {
                    "passed": False,
                    "failed_checks": ["SYS.L1 断言失败：秘密 api_key=API-KEY-SECRET-789"],
                    "details": {
                        "sys_replay": {
                            "run_mode": "REAL",
                            "per_scenario_results": [{
                                "scenario_id": "SC-02",
                                "passed": False,
                                "errors": ["SC-02: Bearer BEARER-SECRET-456 不一致"],
                            }],
                            "errors": ["SC-02: Bearer BEARER-SECRET-456 不一致"],
                            "run_log": "Authorization: Bearer BEARER-SECRET-456 key=KEYVAL-SECRET",
                        },
                    },
                    "check_records": [],
                },
            },
            {
                "check_id": "REPAIR.PATCH.v1",
                "result": "FAIL",
                "detail": "受限修复未完成",
                "evidence": {
                    "outcome": "escalated",
                    "stop_reason": "repair_limit_reached",
                    "last_detail": "key=KEYVAL-SECRET",
                    "rounds": [{"round": 1, "authorization_token": "TOKEN-SECRET-1"}],
                },
            },
        ]
        self._seed_waiting_item(rt, project, feedback=["旧失败体检"], checks=checks)
        # Seed secret-bearing roster and claim token, then one secret-bearing event.
        with rt._lock:
            session, _bundle = rt._require_project(project)
            key = (session.project_id, session.spec_version)
            with closing(rt.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = rt.service._load(db, key)
                item = plan["dispatched"][BOOT]["items"][TASK]
                item["claim"] = {
                    "generation": 9,
                    "token": "CLAIM-TOKEN-SECRET-ABC",
                    "expires_at": 9999999999.0,
                }
                item["feedback"] = ["旧失败体检 api_key=API-KEY-SECRET-789"]
                plan["dispatched"][BOOT]["state_revision"] += 1
                item["state_revision"] += 1
                rt.service._save(db, key, plan)
                roster_row = db.execute(
                    "SELECT roster FROM execution_ai_settings WHERE project_id=?",
                    (project,),
                ).fetchone()
                roster_payload = (
                    json.loads(roster_row[0]) if roster_row
                    else Roster.defaults().model_dump(mode="json")
                )
                roster_payload["producers"][0]["api_key"] = "sk-roster-SECRET-9999999999"
                db.execute(
                    "INSERT OR REPLACE INTO execution_ai_settings(project_id,revision,roster) VALUES (?,?,?)",
                    (project, 7, json.dumps(roster_payload, ensure_ascii=False)),
                )
                db.execute(
                    "INSERT INTO execution_events(project_id,spec_version,event) VALUES (?,?,?)",
                    (project, SPEC, json.dumps({
                        "event_type": "ai_call_failed",
                        "payload": {
                            "task_id": TASK,
                            "message": "Bearer BEARER-SECRET-456 api_key=API-KEY-SECRET-789",
                            "api_key": "sk-event-SECRET-0000000000",
                            "claim_token": "CLAIM-TOKEN-SECRET-ABC",
                            "nested": {"password": "PASSWORD-SECRET-1"},
                        },
                    }, ensure_ascii=False)),
                )
        rt.invalidate_snapshot_cache(project)

        with closing(rt.service._connect()) as db:
            plan_before = db.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                (project, SPEC),
            ).fetchone()[0]
            events_before = db.execute(
                "SELECT COUNT(*) FROM execution_events WHERE project_id=? AND spec_version=?",
                (project, SPEC),
            ).fetchone()[0]
        files_before = sorted(str(p.relative_to(rt.state_root)) for p in rt.state_root.rglob("*"))

        status, data, raw_bytes = _http_request(
            rt, "GET", f"/api/projects/{project}/items/{TASK}/diagnostic",
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        for key_name in (
            "project_id", "project_name", "spec_version", "item_id", "group_id",
            "state", "discipline", "model_settings", "diagnostic_summary",
            "failed_checks", "per_scenario_results", "run_log", "repair",
            "files", "recent_events", "exported_at",
        ):
            self.assertIn(key_name, data)
        self.assertEqual(data["item_id"], TASK)
        self.assertEqual(data["group_id"], BOOT)
        self.assertEqual(data["state"], "WAITING_DISPOSITION")
        self.assertEqual(data["diagnostic_summary"]["category"], "scenario_replay")
        self.assertTrue(data["failed_checks"])
        self.assertEqual(data["per_scenario_results"][0]["scenario_id"], "SC-02")
        self.assertIn("***REDACTED***", str(data["run_log"]))
        self.assertIsInstance(data["repair"], dict)
        self.assertEqual(data["repair"]["outcome"], "escalated")
        self.assertTrue(data["files"])
        self.assertEqual(set(data["files"][0].keys()), {"path", "sha256", "bytes"})
        self.assertNotIn("text", data["files"][0])
        self.assertTrue(data["recent_events"])
        self.assertTrue(data["exported_at"])

        dumped = raw_bytes.decode("utf-8")
        for forbidden_value in (
            "sk-live-SECRET-1234567890abcdef",
            "API-KEY-SECRET-789",
            "BEARER-SECRET-456",
            "KEYVAL-SECRET",
            "sk-roster-SECRET-9999999999",
            "sk-event-SECRET-0000000000",
            "CLAIM-TOKEN-SECRET-ABC",
            "PASSWORD-SECRET-1",
            "TOKEN-SECRET-1",
        ):
            self.assertNotIn(forbidden_value, dumped, forbidden_value)
        self.assertNotIn("Bearer", dumped)
        self.assertNotIn('"api_key"', dumped)
        self.assertNotIn('"claim_token"', dumped)

        # Recursive key scrub check.
        def _walk(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    low = str(k).lower()
                    self.assertNotIn("api_key", low)
                    self.assertNotIn("claim_token", low)
                    self.assertNotEqual(low, "token")
                    self.assertNotEqual(low, "password")
                    self.assertNotEqual(low, "secret")
                    _walk(v)
            elif isinstance(obj, list):
                for x in obj:
                    _walk(x)
        _walk(data)

        with closing(rt.service._connect()) as db:
            plan_after = db.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                (project, SPEC),
            ).fetchone()[0]
            events_after = db.execute(
                "SELECT COUNT(*) FROM execution_events WHERE project_id=? AND spec_version=?",
                (project, SPEC),
            ).fetchone()[0]
        files_after = sorted(str(p.relative_to(rt.state_root)) for p in rt.state_root.rglob("*"))
        self.assertEqual(plan_after, plan_before)
        self.assertEqual(events_after, events_before)
        self.assertEqual(files_after, files_before)


class LegacyResetRemovalTest(_RuntimeFixture):
    def test_old_reset_method_removed_and_server_uses_review_implementation(self) -> None:
        self.assertFalse(hasattr(ExecutionService, "reset_autorun_retries"))
        server_src = (ROOT / "execution_plane" / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("service.reset_autorun_retries(", server_src)
        self.assertIn("_reset_group_autorun_retries", server_src)
        self.assertIn("self.service._reset_autorun_retries", server_src)

        rt, project = self._runtime()
        self._dispatch_boot(rt)

        def _mut(plan):
            grp = plan["dispatched"][BOOT]
            item = grp["items"][TASK]
            item["state"] = "WAITING_DISPOSITION"
            item["claim"] = None
            item["autorun_retry_count"] = 3
            item["machine_failure_streak"] = 2
            item["blocking"] = {
                "block_id": "BLK-RESET",
                "task_id": TASK,
                "kind": "retry_exhausted",
                "reason": "自动重试耗尽",
                "round": 1,
                "blocked_since": "2026-12-29T00:00:00Z",
            }
            item["state_revision"] = int(item.get("state_revision") or 0) + 1
            grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
        self._mutate_plan(rt, project, _mut)
        count = rt._reset_group_autorun_retries(project, BOOT, "统一口径重置")
        self.assertEqual(count, 1)
        item = rt.get_snapshot(project)["groups"][BOOT]["items"][TASK]
        self.assertEqual(item["state"], "QUEUED")
        self.assertNotIn("blocking", item)
        self.assertEqual(item["autorun_retry_count"], 0)
        self.assertEqual(item["machine_failure_streak"], 0)
        reset_events = [
            e for e in rt.list_events(project)
            if e.get("event_type") == "autorun_retries_reset"
        ]
        self.assertEqual(len(reset_events), 1)
        self.assertEqual(reset_events[0]["payload"]["reason"], "统一口径重置")
        self.assertEqual(reset_events[0]["payload"]["task_id"], TASK)


if __name__ == "__main__":
    unittest.main()

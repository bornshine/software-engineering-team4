from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

import model_library
from deliberation.adapters.base import (
    AdapterRegistry,
    AdapterResponse,
    _FailoverRuntimeAdapter,
    _is_failover_worthy_error,
)
from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    DeliberationError,
    DeliberationStage,
    Step0FormInput,
)
from deliberation.server import DeliberationHTTPServer
from deliberation.step3_tree_fill import run_step3_tree_fill as real_run_step3_tree_fill

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_engine(tmp_dir: Path, *, force_mock: bool = True) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    cfg["model_pool"] = {"auto_discover": False}
    if not force_mock:
        cfg["test_mode"] = {"all_adapters_mock": False}
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=force_mock)


def _advance_to_step2_frozen(eng: DeliberationEngine, project_id: str = "demo-proj") -> Any:
    sess = eng.create_project(
        Step0FormInput(
            project_id=project_id,
            input_mode="form",
            seed_idea="西游记·女儿国：误饮子母河水的七日朝堂问心局，在冷静国主与保守太师间借礼法破局",
            negatives=["禁写实3D重资产", "禁低俗猎奇笑料"],
            scope_tier="indie_stylized_2d",
            lead_pillars=["narrative", "gameplay"],
            ideation_mode="diverge",
        )
    )
    for _ in range(2):
        ps = sess.pillar_states[sess.active_pillar_index]
        greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard]
        sess, res = eng.step1_check_fusion(
            project_id,
            main_card_id=greens[0].card_id,
            sub_card_ids=[greens[1].card_id],
        )
        assert res.overall == "COMPATIBLE"
        sess = eng.step1_confirm_pillar(project_id)

    for p in list(sess.step2.pile_a_proposals):
        sess = eng.step2_decide_pile_a(project_id, proposal_id=p.proposal_id, action="ACCEPT")
    for c in list(sess.step2.pile_b_conflicts):
        sess = eng.step2_resolve_pile_b(project_id, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
    sess = eng.step2_merge_and_verify(project_id)
    assert sess.stage == DeliberationStage.STEP2_FROZEN
    return sess


class _FakeApiAdapter:
    def __init__(
        self,
        *,
        role: str,
        provider: str,
        model: str,
        ok: bool = True,
        payload: Optional[Dict[str, Any]] = None,
        error_message: str = "",
        mode: str = "api",
    ) -> None:
        self.role = role
        self.mode = mode
        self.provider = provider
        self.model = model
        self._ok = ok
        self._payload = payload or {"ok": True, "model": model}
        self._error_message = error_message
        self.calls = 0
        self._lock = threading.Lock()

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
    ) -> AdapterResponse:
        with self._lock:
            self.calls += 1
        return AdapterResponse(
            ok=self._ok,
            payload=dict(self._payload) if self._ok else {},
            error_message="" if self._ok else self._error_message,
            provider=self.provider,
            model=self.model,
        )


def _http_json(method: str, url: str, body: Optional[Dict[str, Any]] = None) -> tuple[int, Dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw) if raw else {}


class TestL1FailoverErrors(unittest.TestCase):
    def test_failover_worthy_errors(self) -> None:
        positive = [
            "HTTP 401: Unauthorized",
            "HTTP 403 Forbidden",
            "HTTP 404 model not found",
            "HTTP 408 request timeout",
            "HTTP 429: Too Many Requests",
            "HTTP 500 internal server error",
            "HTTP 502 Bad Gateway",
            "HTTP 503 Service Unavailable",
            "HTTP 504 Gateway Timeout",
            "Request timed out after 120s",
            "empty content returned from gateway",
            "模型返回空内容",
            "未返回有效 JSON",
            "JSON 解析失败: Expecting value",
            "rate limit exceeded",
            "quota exhausted for today",
            "model is overloaded",
            "insufficient balance",
            "connection refused",
            "connection reset by peer",
            "invalid api key",
            "CLI exited non-zero (1)",
        ]
        for msg in positive:
            with self.subTest(msg=msg):
                self.assertTrue(_is_failover_worthy_error(msg), f"Expected failover-worthy: {msg}")

        negative = [
            "",
            "   ",
            "业务校验失败：缺少必填字段 seed_idea",
            "schema field count mismatch",
        ]
        for msg in negative:
            with self.subTest(msg=msg):
                self.assertFalse(_is_failover_worthy_error(msg), f"Did not expect failover-worthy: {msg}")


class TestL1RuntimeAutoFailover(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="l1_failover_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _seed_pool(self, eng: DeliberationEngine, *, bad_model: str = "vendor-a/bad-model", good_model: str = "vendor-b/good-model") -> None:
        eng.model_pool.models = [
            model_library.normalize_pool_entry(
                {
                    "id": f"magpie::{bad_model}",
                    "adapter": "api",
                    "provider": "magpie",
                    "runtime": "api",
                    "model": bad_model,
                    "api_base": "http://127.0.0.1:3425/v1",
                    "api_key_env": "MAGPIE_API_KEY",
                    "enabled": True,
                    "available": True,
                    "tags": ["code", "gameplay", "review"],
                }
            ),
            model_library.normalize_pool_entry(
                {
                    "id": f"magpie::{good_model}",
                    "adapter": "api",
                    "provider": "magpie",
                    "runtime": "api",
                    "model": good_model,
                    "api_base": "http://127.0.0.1:3425/v1",
                    "api_key_env": "MAGPIE_API_KEY",
                    "enabled": True,
                    "available": True,
                    "tags": ["code", "gameplay", "review", "fast"],
                }
            ),
        ]
        eng.model_pool.strategy = "free_diverse"
        eng.model_pool.overrides = {}
        eng.model_pool.single_model_id = ""
        eng.model_pool._save()

    def test_force_mock_does_not_wrap_or_failover(self) -> None:
        eng = _make_engine(self._tmp, force_mock=True)
        adp = eng.registry.get("specialist:system")
        self.assertNotIsInstance(adp, _FailoverRuntimeAdapter)
        self.assertEqual(adp.mode, "mock")
        self.assertIsNone(
            eng._handle_runtime_model_failover(
                agent_key="specialist:system",
                failed_provider="magpie",
                failed_model="vendor-a/bad-model",
                error_message="HTTP 429 rate limit",
                tried={("magpie", "vendor-a/bad-model")},
            )
        )

    def test_live_failover_swaps_to_healthy_candidate_and_emits_event(self) -> None:
        eng = _make_engine(self._tmp, force_mock=False)
        self._seed_pool(eng)

        bad_adp = _FakeApiAdapter(
            role="specialist:system",
            provider="magpie",
            model="vendor-a/bad-model",
            ok=False,
            error_message="HTTP 429: Too Many Requests",
        )
        good_adp = _FakeApiAdapter(
            role="specialist:system",
            provider="magpie",
            model="vendor-b/good-model",
            ok=True,
            payload={"answer": "recovered"},
        )
        eng.registry._adapters["specialist:system"] = bad_adp

        events: List[Dict[str, Any]] = []
        eng.registry.add_failover_listener(events.append)

        def _fake_probe(entry: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
            return {
                "id": entry.get("id", ""),
                "ok": entry.get("model") == "vendor-b/good-model",
                "latency_sec": 0.05,
                "error_message": "",
            }

        def _fake_make(role: str, spec: Dict[str, Any]) -> Any:
            if spec.get("model") == "vendor-b/good-model":
                return good_adp
            return bad_adp

        with (
            mock.patch.object(model_library, "probe_pool_model", side_effect=_fake_probe) as m_probe,
            mock.patch.object(eng.registry, "_make_adapter", side_effect=_fake_make),
        ):
            proxy = eng.registry.get("specialist:system")
            self.assertIsInstance(proxy, _FailoverRuntimeAdapter)
            # raw adapter remains intact in _adapters prior to swap
            self.assertIs(eng.registry._adapters["specialist:system"], bad_adp)

            resp = proxy.invoke("sys_fill", "sys", {"k": 1})

        self.assertTrue(resp.ok)
        self.assertEqual(resp.model, "vendor-b/good-model")
        self.assertEqual(resp.payload, {"answer": "recovered"})
        self.assertEqual(bad_adp.calls, 1)
        self.assertEqual(good_adp.calls, 1)
        self.assertEqual(m_probe.call_count, 1)
        self.assertIs(eng.registry._adapters["specialist:system"], good_adp)
        self.assertTrue((self._tmp / ".deliberation" / "_runtime_settings.json").exists())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["agent_key"], "specialist:system")
        self.assertEqual(events[0]["from_model"], "vendor-a/bad-model")
        self.assertEqual(events[0]["to_model"], "vendor-b/good-model")

    def test_concurrent_failover_probes_only_once(self) -> None:
        eng = _make_engine(self._tmp, force_mock=False)
        self._seed_pool(eng)

        bad_adp = _FakeApiAdapter(
            role="specialist:system",
            provider="magpie",
            model="vendor-a/bad-model",
            ok=False,
            error_message="empty content from gateway",
        )
        good_adp = _FakeApiAdapter(
            role="specialist:system",
            provider="magpie",
            model="vendor-b/good-model",
            ok=True,
            payload={"ok": "yes"},
        )
        eng.registry._adapters["specialist:system"] = bad_adp

        probe_calls = 0
        probe_lock = threading.Lock()
        barrier = threading.Barrier(3)

        def _slow_probe(entry: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
            nonlocal probe_calls
            with probe_lock:
                probe_calls += 1
            time.sleep(0.08)
            return {
                "id": entry.get("id", ""),
                "ok": entry.get("model") == "vendor-b/good-model",
                "latency_sec": 0.08,
                "error_message": "",
            }

        def _fake_make(role: str, spec: Dict[str, Any]) -> Any:
            return good_adp if spec.get("model") == "vendor-b/good-model" else bad_adp

        proxies = [eng.registry.get("specialist:system") for _ in range(3)]
        results: List[AdapterResponse] = []
        res_lock = threading.Lock()

        def _worker(px: Any) -> None:
            barrier.wait(timeout=5)
            r = px.invoke("sys_fill", "sys", {"n": 1})
            with res_lock:
                results.append(r)

        with (
            mock.patch.object(model_library, "probe_pool_model", side_effect=_slow_probe),
            mock.patch.object(eng.registry, "_make_adapter", side_effect=_fake_make),
        ):
            threads = [threading.Thread(target=_worker, args=(px,)) for px in proxies]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(len(results), 3)
        self.assertTrue(all(r.ok and r.model == "vendor-b/good-model" for r in results))
        self.assertEqual(probe_calls, 1)

    def test_configured_fallback_preferred_before_pool_handler(self) -> None:
        eng = _make_engine(self._tmp, force_mock=False)
        bad_adp = _FakeApiAdapter(
            role="reviewer:tech",
            provider="magpie",
            model="primary-bad",
            ok=False,
            error_message="HTTP 502 Bad Gateway",
        )
        fb_adp = _FakeApiAdapter(
            role="reviewer:tech:fallback",
            provider="magpie",
            model="configured-fb",
            ok=True,
            payload={"via": "fallback"},
        )
        eng.registry._adapters["reviewer:tech"] = bad_adp
        eng.registry._fallbacks["reviewer:tech"] = fb_adp

        with mock.patch.object(eng.model_pool, "failover_failed_model") as m_pool_fo:
            resp = eng.registry.get("reviewer:tech").invoke("review", "sys", {})

        self.assertTrue(resp.ok)
        self.assertEqual(resp.model, "configured-fb")
        self.assertEqual(m_pool_fo.call_count, 0)

    def test_step3_progress_records_failover_notice(self) -> None:
        eng = _make_engine(self._tmp, force_mock=True)
        _advance_to_step2_frozen(eng, "fo-s3")

        def _fake_step3(
            boundary: Any,
            skeleton: Any,
            canon: Any,
            registry: Any,
            **kwargs: Any,
        ) -> Any:
            registry._notify_failover(
                {
                    "agent_key": "specialist:system",
                    "from_model": "vendor-a/old",
                    "to_model": "vendor-b/new",
                    "from_provider": "magpie",
                    "to_provider": "magpie",
                    "task_kind": "sys_fill",
                    "reason": "HTTP 429",
                    "at": "2026-12-28T06:00:00Z",
                }
            )
            return real_run_step3_tree_fill(boundary, skeleton, canon, registry)

        with mock.patch("deliberation.engine.run_step3_tree_fill", side_effect=_fake_step3):
            eng.step3_run_tree_fill("fo-s3")

        prog = eng.get_step3_progress("fo-s3")
        self.assertEqual(prog["status"], "done")
        self.assertEqual(len(prog["failovers"]), 1)
        self.assertEqual(prog["failovers"][0]["from_model"], "vendor-a/old")
        self.assertEqual(prog["failovers"][0]["to_model"], "vendor-b/new")


class TestStep3ProgressAndAsyncHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="l1_s3_prog_test_"))
        self.eng = _make_engine(self._tmp, force_mock=True)
        self.server = DeliberationHTTPServer(("127.0.0.1", 0), self.eng, REPO_ROOT / "deliberation_frontend")
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_step3_progress_idle_running_done_and_idempotent_double_post(self) -> None:
        pid = "async-proj"
        _advance_to_step2_frozen(self.eng, pid)

        code, prog_idle = _http_json("GET", f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/progress")
        self.assertEqual(code, 200)
        self.assertEqual(prog_idle["status"], "idle")
        self.assertEqual(prog_idle["percent"], 0)
        self.assertGreater(prog_idle["systems_total"], 0)
        self.assertGreater(prog_idle["scenes_total"], 0)

        started_ev = threading.Event()
        release_ev = threading.Event()
        run_calls = 0
        run_lock = threading.Lock()

        def _gated_step3(
            boundary: Any,
            skeleton: Any,
            canon: Any,
            registry: Any,
            **kwargs: Any,
        ) -> Any:
            nonlocal run_calls
            with run_lock:
                run_calls += 1
            on_progress: Optional[Callable[[Dict[str, Any]], None]] = kwargs.get("on_progress")
            if callable(on_progress):
                on_progress(
                    {
                        "phase": "systems",
                        "phase_label": "撰写核心系统规则",
                        "systems_done": 1,
                        "systems_total": len(skeleton.systems),
                        "scenes_done": 0,
                        "scenes_total": sum(len(r.leaves) for r in skeleton.world_regions),
                        "matrix_done": False,
                        "copywriting_done": False,
                        "echoes_done": 0,
                        "echoes_total": 4,
                        "completed_units": 1,
                        "total_units": len(skeleton.systems) + sum(len(r.leaves) for r in skeleton.world_regions) + 6,
                        "percent": 25,
                        "current_label": "已完成系统 1",
                        "active_workers": ["系统专家"],
                    }
                )
            started_ev.set()
            release_ev.wait(timeout=10)
            return real_run_step3_tree_fill(boundary, skeleton, canon, registry)

        with mock.patch("deliberation.engine.run_step3_tree_fill", side_effect=_gated_step3):
            code1, res1 = _http_json(
                "POST",
                f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/fill",
                {"async": True},
            )
            self.assertEqual(code1, 202)
            self.assertTrue(res1["accepted"])
            self.assertEqual(res1["progress"]["status"], "running")

            self.assertTrue(started_ev.wait(timeout=5))

            # Double-POST while running must be idempotent
            code2, res2 = _http_json(
                "POST",
                f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/fill",
                {"async": True},
            )
            self.assertEqual(code2, 202)
            self.assertTrue(res2["accepted"])
            self.assertEqual(res2["progress"]["status"], "running")

            code_mid, prog_mid = _http_json("GET", f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/progress")
            self.assertEqual(code_mid, 200)
            self.assertEqual(prog_mid["status"], "running")
            self.assertNotIn("started_mono", prog_mid)

            release_ev.set()

            deadline = time.time() + 15
            prog_end: Dict[str, Any] = {}
            while time.time() < deadline:
                _, prog_end = _http_json("GET", f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/progress")
                if prog_end.get("status") == "done":
                    break
                time.sleep(0.05)

        self.assertEqual(prog_end.get("status"), "done")
        self.assertEqual(prog_end.get("percent"), 100)
        self.assertEqual(run_calls, 1)
        sess = self.eng.get_session(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP3_FILLED)
        self.assertGreater(len(sess.step3.system_fills), 0)

    def test_step3_sync_route_remains_backward_compatible(self) -> None:
        pid = "sync-proj"
        _advance_to_step2_frozen(self.eng, pid)

        code, resp = _http_json(
            "POST",
            f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/fill",
            {},
        )
        self.assertEqual(code, 200)
        self.assertIn("session", resp)
        self.assertEqual(resp["session"]["stage"], "STEP3_FILLED")

        code_p, prog = _http_json("GET", f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/progress")
        self.assertEqual(code_p, 200)
        self.assertEqual(prog["status"], "done")
        self.assertEqual(prog["percent"], 100)

    def test_step3_async_rejects_unfrozen_skeleton_synchronously(self) -> None:
        pid = "unfrozen-proj"
        self.eng.create_project(
            Step0FormInput(
                project_id=pid,
                input_mode="form",
                seed_idea="一个极简像素潜行小游戏，躲避巡逻灯塔拿到钥匙开门通关",
                scope_tier="micro_2d",
                lead_pillars=["gameplay", "art"],
                ideation_mode="diverge",
            )
        )
        code, resp = _http_json(
            "POST",
            f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/fill",
            {"async": True},
        )
        self.assertEqual(code, 400)
        self.assertEqual(resp.get("error_code"), "ERR_STEP3_SKELETON_NOT_FROZEN")

    def test_step3_progress_records_error_state(self) -> None:
        pid = "err-proj"
        _advance_to_step2_frozen(self.eng, pid)

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise DeliberationError("ERR_STEP3_BOOM", "模拟专家超时中断")

        with mock.patch("deliberation.engine.run_step3_tree_fill", side_effect=_boom):
            code, res = _http_json(
                "POST",
                f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/fill",
                {"async": True},
            )
            self.assertEqual(code, 202)
            deadline = time.time() + 10
            prog: Dict[str, Any] = {}
            while time.time() < deadline:
                _, prog = _http_json("GET", f"http://127.0.0.1:{self.port}/api/projects/{pid}/step3/progress")
                if prog.get("status") == "error":
                    break
                time.sleep(0.05)

        self.assertEqual(prog.get("status"), "error")
        self.assertEqual(prog.get("error_code"), "ERR_STEP3_BOOM")
        self.assertIn("模拟专家超时中断", prog.get("error", ""))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List

from model_library import ModelPoolStore, probe_pool_model, resolve_all_layer_routing
from se_contracts.model_pool import BANNED_MODELS


def _make_entry(
    entry_id: str,
    model: str,
    *,
    vendor: str = "vendor-a",
    tags: List[str] | None = None,
    probe_status: str = "",
    enabled: bool = True,
    free_priority: bool = True,
    adapter: str = "api",
    provider: str = "magpie",
) -> Dict[str, Any]:
    return {
        "id": entry_id,
        "label": model,
        "adapter": adapter,
        "provider": provider,
        "runtime": "api" if adapter == "api" else provider,
        "model": model,
        "api_base": "http://127.0.0.1:3425/v1" if adapter == "api" else "",
        "api_key_env": "MAGPIE_API_KEY",
        "vendor": vendor,
        "modality": "chat",
        "tags": list(tags or ["code", "review"]),
        "free_priority": free_priority,
        "enabled": enabled,
        "origin": "manual",
        "probe_status": probe_status,
    }


def _make_store(tmp_dir: str, models: List[Dict[str, Any]], **settings: Any) -> tuple[ModelPoolStore, Path]:
    settings_path = Path(tmp_dir) / "_model_pool.json"
    payload = {
        "strategy": settings.get("strategy", "free_diverse"),
        "single_model_id": settings.get("single_model_id", ""),
        "overrides": settings.get("overrides", {}),
        "custom_endpoints": [],
        "models": models,
    }
    settings_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    store = ModelPoolStore(settings_path=settings_path, auto_discover=False)
    return store, settings_path


class TestModelPoolProbeFailover(unittest.TestCase):
    def test_routing_strongly_prefers_ok_over_unprobed_and_excludes_fail(self) -> None:
        pool = [
            # 完美标签 + 极速 + 免费，但尚未实测
            _make_entry(
                "magpie::untested-perfect",
                "untested-perfect",
                vendor="untested-vendor",
                tags=["fast", "architect", "code", "gameplay", "narrative", "creative", "art", "vision", "review", "audio", "triage"],
                probe_status="",
                free_priority=True,
            ),
            # 实测失败，绝不应被选中
            _make_entry(
                "magpie::failed-model",
                "failed-model",
                vendor="failed-vendor",
                tags=["fast", "architect", "code", "review"],
                probe_status="fail",
                free_priority=True,
            ),
            # 标签普通 + 非免费，但实测 ok -> 必须稳赢所有未测/失败模型
            _make_entry(
                "magpie::verified-ok",
                "verified-ok",
                vendor="ok-vendor",
                tags=["creative"],
                probe_status="ok",
                free_priority=False,
            ),
        ]
        rows, _diag = resolve_all_layer_routing(pool, strategy="free_diverse")
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["model_id"], "magpie::verified-ok", f"role {row['key']} picked {row['model_id']}")

        # speed_first 下 ok 仍应强优先于未测模型
        rows_fast, _ = resolve_all_layer_routing(pool, strategy="speed_first")
        for row in rows_fast:
            self.assertEqual(row["model_id"], "magpie::verified-ok", f"speed_first role {row['key']} picked {row['model_id']}")

    def test_failover_probes_skips_broken_untested_and_persists_ok_winner(self) -> None:
        models = [
            _make_entry("magpie::m-dead", "m-dead", vendor="minimax", tags=["architect", "fast", "code", "review"], probe_status="ok"),
            _make_entry("magpie::m-bad-429", "m-bad-429", vendor="minimax", tags=["architect", "fast", "code", "review"], probe_status=""),
            _make_entry("magpie::m-good", "m-good", vendor="deepseek", tags=["code", "review"], probe_status=""),
        ]
        probed_ids: List[str] = []

        def fake_probe(entry: Dict[str, Any]) -> Dict[str, Any]:
            probed_ids.append(entry["id"])
            if entry["id"] == "magpie::m-bad-429":
                return {"id": entry["id"], "ok": False, "latency_sec": 0.42, "error_message": "HTTP 429: rate limit"}
            return {"id": entry["id"], "ok": True, "latency_sec": 0.31, "error_message": ""}

        with tempfile.TemporaryDirectory() as tmp:
            store, path = _make_store(tmp, models, overrides={"lead_designer": "magpie::m-dead"})
            res = store.failover_failed_model(
                failed_model="m-dead",
                failed_model_id="magpie::m-dead",
                role_key="lead_designer",
                error_message="runtime 429",
                verify_probe=True,
                max_probe_tries=5,
                probe_fn=fake_probe,
            )

            self.assertTrue(res["switched"])
            self.assertTrue(res["verified_by_probe"])
            self.assertEqual(res["new_model_id"], "magpie::m-good")
            self.assertEqual(res["new_probe_status"], "ok")
            self.assertEqual(probed_ids, ["magpie::m-bad-429", "magpie::m-good"])
            self.assertEqual(len(res["probed_attempts"]), 2)
            self.assertFalse(res["probed_attempts"][0]["ok"])
            self.assertIn("429", res["probed_attempts"][0]["error_message"])
            self.assertTrue(res["probed_attempts"][1]["ok"])

            # 验证落盘状态：原失败模型与 429 候选都标 fail，胜出者标 ok，override 已清除
            saved = json.loads(path.read_text(encoding="utf-8"))
            status_map = {m["id"]: m["probe_status"] for m in saved["models"]}
            self.assertEqual(status_map["magpie::m-dead"], "fail")
            self.assertEqual(status_map["magpie::m-bad-429"], "fail")
            self.assertEqual(status_map["magpie::m-good"], "ok")
            self.assertNotIn("lead_designer", saved["overrides"])

    def test_failover_skips_probe_when_verified_ok_candidate_exists(self) -> None:
        models = [
            _make_entry("magpie::m-dead", "m-dead", vendor="v1", tags=["code"], probe_status="ok"),
            _make_entry("magpie::m-untested", "m-untested", vendor="v2", tags=["fast", "code", "review"], probe_status=""),
            _make_entry("magpie::m-ok", "m-ok", vendor="v3", tags=["code"], probe_status="ok"),
        ]
        called: List[str] = []

        def fail_if_called(entry: Dict[str, Any]) -> Dict[str, Any]:
            called.append(entry["id"])
            raise AssertionError("Should not probe when an already-verified ok candidate is available")

        with tempfile.TemporaryDirectory() as tmp:
            store, _path = _make_store(tmp, models)
            res = store.failover_failed_model(
                failed_model_id="magpie::m-dead",
                role_key="exec::producer:system",
                verify_probe=True,
                probe_fn=fail_if_called,
            )
            self.assertTrue(res["switched"])
            self.assertFalse(res["verified_by_probe"])
            self.assertEqual(res["new_model_id"], "magpie::m-ok")
            self.assertEqual(res["new_probe_status"], "ok")
            self.assertEqual(res["probed_attempts"], [])
            self.assertEqual(called, [])

    def test_failover_exhausted_returns_switched_false_cleanly(self) -> None:
        models = [
            _make_entry("magpie::m1", "m1", vendor="v1", probe_status="ok"),
            _make_entry("magpie::m2", "m2", vendor="v2", probe_status=""),
            _make_entry("magpie::m3", "m3", vendor="v3", probe_status=""),
        ]

        def always_fail(entry: Dict[str, Any]) -> Dict[str, Any]:
            return {"id": entry["id"], "ok": False, "latency_sec": 0.1, "error_message": "HTTP 503"}

        with tempfile.TemporaryDirectory() as tmp:
            store, path = _make_store(tmp, models)
            res = store.failover_failed_model(
                failed_model_id="magpie::m1",
                role_key="exec::producer:system",
                verify_probe=True,
                max_probe_tries=5,
                probe_fn=always_fail,
            )
            self.assertFalse(res["switched"])
            self.assertFalse(res["verified_by_probe"])
            self.assertEqual(res["new_model_id"], "")
            self.assertEqual(res["new_probe_status"], "")
            self.assertEqual(len(res["probed_attempts"]), 2)

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(all(m["probe_status"] == "fail" for m in saved["models"]))

    def test_failover_releases_lock_during_probe_io(self) -> None:
        models = [
            _make_entry("magpie::m1", "m1", vendor="v1", probe_status="ok"),
            _make_entry("magpie::m2", "m2", vendor="v2", probe_status=""),
        ]
        lock_acquired_in_other_thread = False

        def lock_check_probe(entry: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal lock_acquired_in_other_thread

            def _try_acquire() -> None:
                nonlocal lock_acquired_in_other_thread
                got = store._lock.acquire(blocking=False)
                if got:
                    lock_acquired_in_other_thread = True
                    store._lock.release()

            t = threading.Thread(target=_try_acquire)
            t.start()
            t.join(timeout=2.0)
            return {"id": entry["id"], "ok": True, "latency_sec": 0.05, "error_message": ""}

        with tempfile.TemporaryDirectory() as tmp:
            store, _path = _make_store(tmp, models)
            res = store.failover_failed_model(
                failed_model_id="magpie::m1",
                role_key="exec::producer:system",
                verify_probe=True,
                probe_fn=lock_check_probe,
            )
            self.assertTrue(res["switched"])
            self.assertTrue(lock_acquired_in_other_thread, "ModelPoolStore._lock must be released during probe I/O")

    def test_failover_single_model_prefers_ok_after_clearing_failed(self) -> None:
        models = [
            _make_entry("magpie::m-untested-first", "m-untested-first", vendor="v1", probe_status=""),
            _make_entry("magpie::m-dead", "m-dead", vendor="v2", probe_status="ok"),
            _make_entry("magpie::m-ok", "m-ok", vendor="v3", probe_status="ok"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store, path = _make_store(tmp, models, strategy="single_model", single_model_id="magpie::m-dead")
            res = store.failover_failed_model(
                failed_model_id="magpie::m-dead",
                role_key="exec::producer:system",
                verify_probe=True,
                probe_fn=lambda e: (_ for _ in ()).throw(AssertionError("should not probe")),
            )
            self.assertTrue(res["switched"])
            self.assertEqual(res["new_model_id"], "magpie::m-ok")
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["single_model_id"], "")

    def test_probe_enabled_models_only_unprobed_and_include_failed(self) -> None:
        models = [
            _make_entry("magpie::ok-1", "ok-1", probe_status="ok"),
            _make_entry("magpie::fail-1", "fail-1", probe_status="fail"),
            _make_entry("magpie::unprobed-1", "unprobed-1", probe_status=""),
            _make_entry("magpie::unprobed-2", "unprobed-2", probe_status=""),
            _make_entry("magpie::disabled", "disabled", probe_status="", enabled=False),
        ]
        seen: List[str] = []

        def fake_probe(entry: Dict[str, Any]) -> Dict[str, Any]:
            seen.append(entry["id"])
            if entry["id"] == "magpie::unprobed-2":
                return {"id": entry["id"], "ok": False, "latency_sec": 0.25, "error_message": "HTTP 401"}
            return {"id": entry["id"], "ok": True, "latency_sec": 0.12, "error_message": ""}

        with tempfile.TemporaryDirectory() as tmp:
            store, path = _make_store(tmp, models)
            snap = store.probe_enabled_models(only_unprobed=True, probe_fn=fake_probe)
            self.assertEqual(set(seen), {"magpie::unprobed-1", "magpie::unprobed-2"})
            summary = snap["probe_summary"]
            self.assertEqual(summary["probed"], 2)
            self.assertEqual(summary["ok"], 1)
            self.assertEqual(summary["fail"], 1)

            saved = json.loads(path.read_text(encoding="utf-8"))
            status_map = {m["id"]: m["probe_status"] for m in saved["models"]}
            self.assertEqual(status_map["magpie::ok-1"], "ok")
            self.assertEqual(status_map["magpie::fail-1"], "fail")
            self.assertEqual(status_map["magpie::unprobed-1"], "ok")
            self.assertEqual(status_map["magpie::unprobed-2"], "fail")
            self.assertEqual(status_map["magpie::disabled"], "")

            # 再测 include_failed=False 时，仅重测 ok 的启用模型
            seen.clear()
            snap2 = store.probe_enabled_models(only_unprobed=False, include_failed=False, probe_fn=fake_probe)
            self.assertEqual(set(seen), {"magpie::ok-1", "magpie::unprobed-1"})
            self.assertEqual(snap2["probe_summary"]["probed"], 2)

    def test_probe_pool_model_rejects_banned_and_accepts_mock(self) -> None:
        banned_name = sorted(BANNED_MODELS)[0]
        res_banned = probe_pool_model(_make_entry("magpie::banned", banned_name))
        self.assertFalse(res_banned["ok"])
        self.assertIn("禁用", res_banned["error_message"])

        res_mock = probe_pool_model(_make_entry("mock::m", "mock-v1", adapter="mock", provider="mock"))
        self.assertTrue(res_mock["ok"])
        self.assertEqual(res_mock["error_message"], "")


if __name__ == "__main__":
    unittest.main()

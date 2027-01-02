"""Tests for lightweight /live-status snapshot fast path and cache invalidation."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

from execution_plane import StandaloneExecutionRuntime
from execution_plane.server import ExecutionHTTPServer, ExecutionRequestHandler
from se_contracts.schemas import TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

MULTI_GROUP_TEMPLATE = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-LS-A
    checkpoint: TG-LS-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-LS-B
    checkpoint: TG-LS-B-M1
    items:
      - {task_id: SYS-002, rigidity: RIGID}
  - group_id: TG-LS-C
    checkpoint: TG-LS-C-M1
    items:
      - {task_id: NAR-002, rigidity: AUTO, landing: none}
"""


def _capture_live_status(rt, project_id: str) -> dict:
    captured: dict = {}

    class _Handler:
        server = type("Srv", (), {"runtime": rt})()

        def _send_json(self, code: int, data: dict) -> None:
            captured["code"] = code
            captured["data"] = data

        def _send_error_json(self, code: int, err_code: str, msg: str, details=None) -> None:
            raise AssertionError(f"unexpected error {code} {err_code}: {msg}")

    ExecutionRequestHandler._live_status(_Handler(), project_id)
    assert captured.get("code") == 200
    return captured["data"]


class LiveStatusFastPathTest(unittest.TestCase):
    def _new_runtime(self, template_text: str = MULTI_GROUP_TEMPLATE):
        tmp = tempfile.TemporaryDirectory(prefix="l3-ls-fast-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "template.yaml"
        tpl.write_text(template_text, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        sess = rt._sessions[PROJECT]
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
        return rt

    def test_lightweight_live_status_matches_full_snapshot_across_states(self):
        rt = self._new_runtime()
        key = (PROJECT, SPEC)
        # Dispatch A and B; leave C undispatched (tests runnable plan group).
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-LS-A", "spec_version": SPEC, "command_id": "cmd-ls-a"})
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-LS-B", "spec_version": SPEC, "command_id": "cmd-ls-b"})

        # Seed rich states: EXECUTING, PENDING_GOD with AI.REVIEW.v1 + files,
        # pending_review group, last_ai_error, MILESTONE_ACTIVE delivery,
        # plus REJECTED (later superseded/merged) and active REJECTED/SUSPENDED_REQ_DEFECT packages.
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            grp_a = plan["dispatched"]["TG-LS-A"]
            grp_a["delivery"] = {
                "status": "MILESTONE_ACTIVE",
                "package_sha256": "b" * 64,
                "candidate_commit": "c" * 40,
                "extra_heavy": "x" * 20000,
            }
            for item in grp_a["items"].values():
                item["state"] = "APPROVED"
                item["versions"] = [{
                    "version": 1,
                    "sha256": "1" * 64,
                    "checks": [{"check_id": "OTHER", "detail": "big" * 500}],
                    "files": [{"path": "game/src/a.js", "sha256": "2" * 64, "text": "console.log(1);\n" * 500}],
                }]

            grp_b = plan["dispatched"]["TG-LS-B"]
            b_items = list(grp_b["items"].values())
            item0 = b_items[0]
            item0["state"] = "PENDING_GOD"
            item0["acceptance_criteria"] = ["AC-1 must pass", "AC-2 visual ok"]
            item0["versions"] = [{
                "version": 2,
                "sha256": "3" * 64,
                "checks": [
                    {"check_id": "L1.SYNTAX", "detail": "ok"},
                    {"check_id": "AI.REVIEW.v1", "detail": "评审通过，构图清晰" * 20, "message": "fallback"},
                ],
                "files": [
                    {"path": "game/assets/hero.svg", "sha256": "4" * 64, "text": "<svg></svg>" * 200},
                    {"path": "game/assets/sfx.wav", "sha256": "5" * 64, "bytes": 4096},
                ],
            }]
            # Also attach an extra synthetic EXECUTING item and an AI error item on a cloned group.
            grp_err = json.loads(json.dumps(grp_b))
            grp_err["group_id"] = "TG-LS-ERR"
            grp_err["manifest"]["authorization_id"] = "auth-err-1"
            grp_err["pending_review"] = None
            err_item = next(iter(grp_err["items"].values()))
            err_item["state"] = "QUEUED"
            err_item["versions"] = []
            err_item["last_ai_error"] = {
                "model": "gpt-test",
                "details": {"model": "gpt-detail"},
                "message": "rate limited 429 " * 20,
                "error_code": "ERR_RATE_LIMIT",
            }
            plan["groups"]["TG-LS-ERR"] = json.loads(json.dumps(plan["groups"]["TG-LS-B"]))
            plan["groups"]["TG-LS-ERR"]["group_id"] = "TG-LS-ERR"
            plan["dispatched"]["TG-LS-ERR"] = grp_err

            grp_pr = json.loads(json.dumps(grp_b))
            grp_pr["group_id"] = "TG-LS-PR"
            grp_pr["manifest"]["authorization_id"] = "auth-pr-1"
            grp_pr["pending_review"] = {"reason": "需要人工复核音频", "stage": "E8"}
            plan["groups"]["TG-LS-PR"] = json.loads(json.dumps(plan["groups"]["TG-LS-B"]))
            plan["groups"]["TG-LS-PR"]["group_id"] = "TG-LS-PR"
            plan["dispatched"]["TG-LS-PR"] = grp_pr

            grp_ex = json.loads(json.dumps(grp_b))
            grp_ex["group_id"] = "TG-LS-EX"
            grp_ex["manifest"]["authorization_id"] = "auth-ex-1"
            ex_item = next(iter(grp_ex["items"].values()))
            ex_item["state"] = "EXECUTING"
            ex_item["claim"] = {"expires_at": time.time() + 300}
            plan["groups"]["TG-LS-EX"] = json.loads(json.dumps(plan["groups"]["TG-LS-B"]))
            plan["groups"]["TG-LS-EX"]["group_id"] = "TG-LS-EX"
            plan["dispatched"]["TG-LS-EX"] = grp_ex

            rt.service._save(db, key, plan)

            # Seed total_integration + total_packages rows in the same DB.
            db.execute(
                "INSERT OR REPLACE INTO total_integration "
                "(project_id, spec_version, state, repo_path, head_commit, head_tree, "
                "rework_generation, state_revision, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (PROJECT, SPEC, "COLLECTING", str(rt.state_root / "repo"), "d" * 40, "e" * 40, 1, 5,
                 "2026-12-28T00:00:00Z", "2026-12-28T00:01:00Z"),
            )
            # Group A had a REJECTED then MERGED package -> latest is MERGED, NOT in rejected_packages.
            db.execute(
                "INSERT INTO total_packages "
                "(project_id, spec_version, group_id, package_sha256, candidate_id, merge_revision, "
                "status, integration_base, candidate_commit, candidate_tree, receipt, failure, payload, "
                "promotion_pending, attempt, submitted_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (PROJECT, SPEC, "TG-LS-A", "a1", "c1", 1, "REJECTED", "", "", "", None,
                 json.dumps({"code": "OLD_FAIL", "detail": "should not appear"}), "{}", 0, 1,
                 "2026-12-28T00:00:01Z", "2026-12-28T00:00:01Z"),
            )
            db.execute(
                "INSERT INTO total_packages "
                "(project_id, spec_version, group_id, package_sha256, candidate_id, merge_revision, "
                "status, integration_base, candidate_commit, candidate_tree, receipt, failure, payload, "
                "promotion_pending, attempt, submitted_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (PROJECT, SPEC, "TG-LS-A", "a2", "c2", 2, "MERGED", "", "c" * 40, "t" * 40, None,
                 None, "{}", 0, 2, "2026-12-28T00:00:05Z", "2026-12-28T00:00:05Z"),
            )
            # Group B latest is REJECTED with findings list.
            db.execute(
                "INSERT INTO total_packages "
                "(project_id, spec_version, group_id, package_sha256, candidate_id, merge_revision, "
                "status, integration_base, candidate_commit, candidate_tree, receipt, failure, payload, "
                "promotion_pending, attempt, submitted_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (PROJECT, SPEC, "TG-LS-B", "b1", "c3", 1, "REJECTED", "", "", "", None,
                 json.dumps({
                     "code": "E8_L2_QA_FAILED",
                     "detail": "missing win transition " * 80,
                     "evidence": {"findings": [{"id": "F1"}, {"id": "F2"}]},
                 }),
                 "{}", 0, 1, "2026-12-28T00:00:10Z", "2026-12-28T00:00:10Z"),
            )

        full_snap = rt.get_snapshot(PROJECT)
        light_snap = rt.get_live_status_snapshot(PROJECT)

        # Ensure heavy sections are stripped from the lightweight snapshot.
        self.assertNotIn("station_board", light_snap)
        self.assertNotIn("historical_deliveries", light_snap)
        for grp in light_snap["groups"].values():
            self.assertNotIn("timeline", grp)
            self.assertNotIn("evidence_catalog", grp)
            for it in grp["items"].values():
                if it.get("artifact"):
                    for f in it["artifact"].get("files") or []:
                        self.assertNotIn("preview", f)

        # Compare /live-status JSON output byte-for-byte semantically.
        full_rt = type("FullRT", (), {"service": rt.service, "get_snapshot": lambda self, pid: full_snap})()
        light_rt = type("LightRT", (), {"service": rt.service, "get_live_status_snapshot": lambda self, pid: light_snap})()

        # Patch _draft on full/light isn't needed; both ran on the same plan state.
        # Note: TG-LS-ERR/PR/EX are synthetic plan entries, so verify plan_error didn't mask anything.
        full_payload = _capture_live_status(full_rt, PROJECT)
        light_payload = _capture_live_status(light_rt, PROJECT)
        self.assertEqual(light_payload, full_payload)
        self.assertEqual(light_payload["merged_groups"], 1)
        self.assertEqual(len(light_payload["pending_reviews"]), 1)
        self.assertEqual(light_payload["pending_reviews"][0]["ai_review_summary"][:4], "评审通过")
        self.assertEqual(len(light_payload["pending_reviews"][0]["files"]), 2)
        self.assertEqual(len(light_payload["pending_group_reviews"]), 1)
        self.assertEqual(len(light_payload["ai_errors"]), 1)
        self.assertEqual(len(light_payload["executing"]), 1)
        self.assertEqual(len(light_payload["rejected_packages"]), 1)
        self.assertEqual(light_payload["rejected_packages"][0]["group_id"], "TG-LS-B")
        self.assertEqual(light_payload["rejected_packages"][0]["finding_count"], 2)

    def test_snapshot_cache_hits_and_invalidates_on_mutations_and_external_events(self):
        rt = self._new_runtime()
        calls = {"light": 0, "full": 0}
        orig_snapshot = rt.service.snapshot

        def counting_snapshot(session, bundle, *, include_heavy=True):
            if include_heavy:
                calls["full"] += 1
            else:
                calls["light"] += 1
            return orig_snapshot(session, bundle, include_heavy=include_heavy)

        with patch.object(rt.service, "snapshot", side_effect=counting_snapshot):
            # Repeated lightweight calls hit cache.
            s1 = rt.get_live_status_snapshot(PROJECT)
            s2 = rt.get_live_status_snapshot(PROJECT)
            self.assertEqual(calls["light"], 1)
            self.assertEqual(s1["last_event_seq"], s2["last_event_seq"])

            # Repeated full JSON calls hit cache independently.
            j1 = rt.get_snapshot_json(PROJECT)
            j2 = rt.get_snapshot_json(PROJECT)
            self.assertEqual(calls["full"], 1)
            self.assertEqual(j1, j2)

            # Mutating command immediately busts both caches (zero staleness).
            rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-LS-A", "spec_version": SPEC, "command_id": "cmd-cache-a"})
            s3 = rt.get_live_status_snapshot(PROJECT)
            j3 = rt.get_snapshot_json(PROJECT)
            self.assertEqual(calls["light"], 2)
            self.assertEqual(calls["full"], 2)
            self.assertIn("TG-LS-A", s3["groups"])
            self.assertIn("TG-LS-A", json.loads(j3.decode("utf-8"))["groups"])

            # Direct service._save() immediately busts cache via _save_gens.
            with closing(rt.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = rt.service._load(db, (PROJECT, SPEC))
                plan["paused_by_orchestrator"] = True
                rt.service._save(db, (PROJECT, SPEC), plan)
            s4 = rt.get_live_status_snapshot(PROJECT)
            self.assertEqual(calls["light"], 3)
            self.assertTrue(s4["paused"])

            # External SQLite insert into execution_events immediately busts cache.
            with closing(sqlite3.connect(rt.service.database)) as ext_db, ext_db:
                ext_db.execute(
                    "INSERT INTO execution_events(project_id, spec_version, event) VALUES (?,?,?)",
                    (PROJECT, SPEC, json.dumps({"event_type": "ext_ping", "payload": {}})),
                )
            s5 = rt.get_live_status_snapshot(PROJECT)
            self.assertEqual(calls["light"], 4)
            self.assertGreater(s5["last_event_seq"], s4["last_event_seq"])

            # External SQLite insert into total_integration/total_packages immediately busts cache.
            with closing(sqlite3.connect(rt.service.database)) as ext_db, ext_db:
                ext_db.execute(
                    "INSERT OR REPLACE INTO total_integration "
                    "(project_id, spec_version, state, repo_path, head_commit, head_tree, "
                    "rework_generation, state_revision, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (PROJECT, SPEC, "COLLECTING", str(rt.state_root / "repo"), "", "", 0, 1,
                     "2026-12-28T00:00:00Z", "2026-12-28T00:02:00Z"),
                )
            s6 = rt.get_live_status_snapshot(PROJECT)
            self.assertEqual(calls["light"], 5)
            self.assertEqual(s6["integration"]["state"], "COLLECTING")

            # Explicit invalidate_snapshot_cache busts immediately even with unchanged DB.
            rt.invalidate_snapshot_cache(PROJECT)
            rt.get_live_status_snapshot(PROJECT)
            self.assertEqual(calls["light"], 6)

    def test_http_live_status_uses_fast_path_and_fallback(self):
        rt = self._new_runtime()
        srv = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        with patch.object(rt, "get_snapshot", side_effect=AssertionError("live-status must not call full get_snapshot")):
            with urlopen(f"{base}/api/projects/{PROJECT}/live-status", timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(payload["project_id"], PROJECT)

        # Fallback when runtime test double lacks get_live_status_snapshot.
        fallback_snap = rt.get_snapshot(PROJECT)
        double_rt = type("LegacyRT", (), {"service": rt.service, "get_snapshot": lambda self, pid: fallback_snap})()
        fb_payload = _capture_live_status(double_rt, PROJECT)
        self.assertEqual(fb_payload["project_id"], PROJECT)

        # Full /execution endpoint serves valid cached JSON bytes.
        with urlopen(f"{base}/api/projects/{PROJECT}/execution", timeout=10) as resp1:
            body1 = resp1.read()
        with urlopen(f"{base}/api/projects/{PROJECT}/execution", timeout=10) as resp2:
            body2 = resp2.read()
        self.assertEqual(body1, body2)
        self.assertEqual(json.loads(body1.decode("utf-8"))["project_id"], PROJECT)

    def test_synthetic_30_group_lightweight_snapshot_speed_and_size(self):
        rt = self._new_runtime()
        key = (PROJECT, SPEC)
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-LS-A", "spec_version": SPEC, "command_id": "cmd-syn-a"})
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            base_entry = json.loads(json.dumps(plan["groups"]["TG-LS-A"]))
            base_disp = json.loads(json.dumps(plan["dispatched"]["TG-LS-A"]))
            big_text = "const line = 'payload';\n" * 1500
            for i in range(30):
                gid = f"TG-SYN-{i:02d}"
                auth_id = f"auth-syn-{i:02d}"
                entry = json.loads(json.dumps(base_entry))
                entry["group_id"] = gid
                disp = json.loads(json.dumps(base_disp))
                disp["group_id"] = gid
                disp["manifest"]["authorization_id"] = auth_id
                for item in disp["items"].values():
                    item["state"] = "APPROVED"
                    item["versions"] = [{
                        "version": 1,
                        "sha256": f"{i:064x}",
                        "files": [{"path": f"game/src/m{i}.js", "sha256": f"{i:064x}", "text": big_text}],
                    }]
                disp["delivery"] = {"status": "MILESTONE_ACTIVE", "blob": "x" * 12000}
                plan["groups"][gid] = entry
                plan["dispatched"][gid] = disp
                for j in range(15):
                    ev = {
                        "event_type": "item_updated",
                        "payload": {"authorization_id": auth_id, "group_id": gid, "blob": "y" * 4000},
                    }
                    db.execute(
                        "INSERT INTO execution_events(project_id, spec_version, event) VALUES (?,?,?)",
                        (PROJECT, SPEC, json.dumps(ev)),
                    )
            rt.service._save(db, key, plan)

        t0 = time.perf_counter()
        full = rt.get_snapshot(PROJECT)
        full_ms = (time.perf_counter() - t0) * 1000
        full_bytes = len(json.dumps(full, ensure_ascii=False).encode("utf-8"))

        t1 = time.perf_counter()
        light = rt.get_live_status_snapshot(PROJECT)
        light_ms = (time.perf_counter() - t1) * 1000
        light_bytes = len(json.dumps(light, ensure_ascii=False).encode("utf-8"))

        t2 = time.perf_counter()
        rt.get_live_status_snapshot(PROJECT)
        cached_ms = (time.perf_counter() - t2) * 1000

        self.assertLess(light_bytes, full_bytes / 10)
        self.assertLess(light_ms, full_ms)
        self.assertLess(cached_ms, 50.0)


if __name__ == "__main__":
    unittest.main()

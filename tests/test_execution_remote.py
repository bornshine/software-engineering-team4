"""Dual-process E1/E8 integration test: independent L2 (`app.py`) <-> independent L3 (`execution_app.py`).

Verifies over HMAC-SHA256 spool (`exec-protocol/v2` + `ArtifactBlobStore`):
1. L2 (`app.py`) dispatches `TG-BOOTSTRAP-TECH` (Option 1A) via E1.
2. Tampered E1 envelopes (bad MAC, expanded write_scope, wrong project/spec/channel/revision) are rejected by L3.
3. L3 (`execution_app.py`) claims, submits, builds candidate, and delivers E8 package via `ArtifactBlobStore`.
4. Tampered E8 deliveries (bad package_sha256, corrupted blob, wrong authorization_id) are rejected by L2.
5. Dirty L2 main workspace triggers `TECH_REJECTED` (`PROJECT_DIRTY`) and leaves `main` untouched; cleaning allows `TECH_ACCEPTED`.
6. Human milestone activation fast-forwards L2 `main`, emits `project_review_result`, and unlocks downstream `TG-GDD-M01` on L3 after restart.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from se_contracts.protocol import payload_bytes

ROOT = Path(__file__).resolve().parents[1]
PROJECT, SPEC = "xiyou-nverguo", "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
FIRST = "TG-GDD-M01"
AUTHORITY, WORKER = "orchestrator", "execution"


class RemoteExecutionTest(unittest.TestCase):
    def setUp(self) -> None:
        # Child processes can briefly keep state/server.lock open on Windows
        # after terminate(); do not turn cleanup races into teardown errors.
        temp = tempfile.TemporaryDirectory(prefix="se-e1-e8-v2-", ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.spool = self.root / "spool"
        (self.root / "engine-settings.json").write_text(
            json.dumps({"default_plugin_id": "web-canvas-ts"}), encoding="utf-8")
        self.keys = {role: secrets.token_hex(32) for role in (AUTHORITY, WORKER)}
        channel_id = uuid4().hex
        self.ports: dict[str, int] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        for role, peer in [(AUTHORITY, WORKER), (WORKER, AUTHORITY)]:
            config = {
                "state_root": str(self.root / role / "state"),
                # Legacy E1/E8 roundtrip: orchestrator owns integration.
                "integration_owner": "orchestrator",
                "workspace_root": str(self.root / role / "workspace"),
                "execution_remote": {
                    "role": role,
                    "project_id": PROJECT,
                    "spec_version": SPEC,
                    "directory": str(self.spool),
                    "channel_id": channel_id,
                    "protocol": "exec-protocol/v2",
                    "send_key_env": f"TEST_REMOTE_{role.upper()}",
                    "receive_key_env": f"TEST_REMOTE_{peer.upper()}",
                },
                # 显式测试模式：允许 mock E8 回执在协议测试中生效（回执仍必须标记 verification_mode=mock）。
                "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
            }
            (self.root / f"{role}.json").write_text(json.dumps(config), encoding="utf-8")
        self.addCleanup(self.stop_all)
        self.start(AUTHORITY)
        self.start(WORKER)

    def start(self, role: str) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.ports[role] = sock.getsockname()[1]
        log = self.root / f"{role}.log"
        env = {**os.environ, **{f"TEST_REMOTE_{name.upper()}": key for name, key in self.keys.items()}}
        entry = "app.py" if role == AUTHORITY else "execution_app.py"
        with log.open("wb") as stream:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    # 两个 CLI 显式 --handoff 载入只读测试夹具，隔离开发机 Studio 的默认引擎。
                    "-c",
                    "import runpy, sys; from pathlib import Path; "
                    "from engine_plugins import registry; "
                    "registry._GLOBAL_REGISTRY = registry.EnginePluginRegistry("
                    "settings_path=Path(sys.argv.pop(1))); "
                    "sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')",
                    str(self.root / "engine-settings.json"),
                    entry,
                    "--mock",
                    "--handoff",
                    str(ROOT / "fixtures" / "handoff" / PROJECT / SPEC),
                    "--config",
                    str(self.root / f"{role}.json"),
                    "--port",
                    str(self.ports[role]),
                ],
                cwd=ROOT,
                env=env,
                stdout=stream,
                stderr=stream,
            )
        self.processes[role] = process
        deadline = time.monotonic() + 20
        health = "/api/projects" if role == AUTHORITY else "/api/health"
        while time.monotonic() < deadline and process.poll() is None:
            try:
                self.api(role, health)
                return
            except (URLError, OSError):
                time.sleep(0.05)
        self.fail(f"{role} ({entry}) failed to boot:\n" + log.read_text(encoding="utf-8", errors="replace"))

    def stop(self, role: str) -> None:
        process = self.processes.pop(role)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def stop_all(self) -> None:
        for role in list(self.processes):
            self.stop(role)

    def api(self, role: str, suffix: str, body: dict | None = None, expected: int = 200) -> dict:
        if suffix.startswith("/api/"):
            path = suffix
        elif role == WORKER:
            path = f"/execution/api/projects/{PROJECT}{suffix}"
        else:
            path = f"/api/projects/{PROJECT}{suffix}"
        url = f"http://127.0.0.1:{self.ports[role]}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        try:
            response = urlopen(Request(url, data=data, headers=headers), timeout=30)
        except HTTPError as exc:
            response = exc
        with response:
            payload = json.load(response)
            self.assertEqual(response.code, expected, payload)
        return payload

    def dispatch(self, role: str, body: dict) -> dict:
        """POST /execution/dispatch returns 202 + job_id; poll the control job and return its result."""
        job = self.api(role, "/execution/dispatch", body, expected=202)
        self.assertIn("job_id", job)
        deadline = time.time() + 120
        while job.get("status") in ("PENDING", "RUNNING"):
            self.assertLess(time.time(), deadline, job)
            time.sleep(0.05)
            job = self.api(role, f"/control-jobs/{job['job_id']}")
        self.assertEqual(job.get("status"), "SUCCEEDED", job)
        return job.get("result") or {}

    def l3_snapshot(self) -> dict:
        return self.api(WORKER, "/execution")

    def l3_group(self, gid: str) -> dict:
        return self.l3_snapshot()["groups"][gid]

    def l3_act(self, action: str, gid: str, expected: int = 200, **values) -> dict:
        group = self.l3_snapshot()["groups"].get(gid)
        body: dict = {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": gid}
        if group:
            body.update(authorization_id=group["manifest"]["authorization_id"], expected_revision=group["state_revision"])
            if group["candidate"]:
                body.update(
                    candidate_id=group["candidate"]["candidate_id"],
                    package_sha256=group["candidate"]["package_sha256"],
                )
        body.update(values)
        return self.api(WORKER, f"/execution/{action}", body, expected=expected)

    def l3_produce(self, gid: str, tid: str) -> None:
        item = self.l3_group(gid)["items"][tid]
        self.l3_act("claim", gid, task_id=tid, expected_revision=item["state_revision"])
        item = self.l3_group(gid)["items"][tid]
        self.l3_act(
            "submit",
            gid,
            task_id=tid,
            expected_revision=item["state_revision"],
            generation=item["claim"]["generation"],
            claim_token=item["claim"]["token"],
        )
        item = self.l3_group(gid)["items"][tid]
        if item["state"] == "PENDING_GOD":
            art = item["artifact"]
            self.l3_act(
                "approve",
                gid,
                task_id=tid,
                expected_revision=item["state_revision"],
                artifact_version=art["version"],
                sha256=art["sha256"],
            )

    def l2_git_head(self) -> str:
        workspace = self.root / AUTHORITY / "workspace" / PROJECT
        return subprocess.check_output(["git", "-C", str(workspace), "rev-parse", "refs/heads/main"], text=True).strip()

    def message(self, role: str, event_type: str) -> Path:
        for path in sorted((self.spool / role / "messages").glob("*.json"), reverse=True):
            if json.loads(path.read_bytes())["event"]["event_type"] == event_type:
                return path
        self.fail(f"No {event_type} from {role}")

    def changed_message(self, path: Path, role: str, mutate, *, signed: bool = True) -> Path:
        wire = json.loads(path.read_bytes())
        wire.pop("mac")
        wire["sequence"] += 100000
        wire["event"]["event_id"] = str(uuid4())
        mutate(wire)
        key = self.keys[role] if signed else secrets.token_hex(32)
        wire["mac"] = hmac.digest(bytes.fromhex(key), payload_bytes(wire), hashlib.sha256).hex()
        target = path.parent / f'{wire["sequence"]:020d}-{wire["event"]["event_id"]}.json'
        target.write_bytes(payload_bytes(wire))
        self.addCleanup(target.unlink, missing_ok=True)
        return target

    def test_independent_l2_app_and_l3_execution_app_e1_e8_roundtrip(self) -> None:
        # 0. 显式 --mock 启动的两个进程必须在 API 上如实标记 mock，而不是伪装 live。
        l3_health = self.api(WORKER, "/api/health")
        self.assertIs(l3_health.get("force_mock"), True, l3_health)
        self.assertEqual(l3_health.get("mode"), "mock", l3_health)
        l2_projects = self.api(AUTHORITY, "/api/projects")
        self.assertIs(l2_projects.get("mock_mode"), True, l2_projects)

        # 1. L2 confirms G1 & dispatches BOOTSTRAP (TECH-001)
        self.api(AUTHORITY, "/gates/G1/decision", {"option": "confirm"})
        # L3 cannot dispatch on its own in remote execution role
        self.l3_act("dispatch", BOOT, expected=409)
        disp = self.dispatch(AUTHORITY, {"group_id": BOOT})
        self.assertEqual(disp["dispatched_groups"], [BOOT])
        self.assertFalse(self.l3_snapshot()["groups"])

        # 2. Tampered E1 envelopes MUST be rejected by L3
        grant = self.message(AUTHORITY, "group_dispatched")
        spoof = self.changed_message(grant, AUTHORITY, lambda w: None, signed=False)
        bad_scope = self.changed_message(
            grant, AUTHORITY, lambda w: w["attachment"]["write_scopes"].update({"TECH-001": ["contracts/"]})
        )
        bad_project = self.changed_message(grant, AUTHORITY, lambda w: w["event"].update(project_id="other"))
        bad_spec = self.changed_message(grant, AUTHORITY, lambda w: w["event"].update(spec_version="v0"))
        bad_channel = self.changed_message(grant, AUTHORITY, lambda w: w.update(channel_id="wrong-ch"))
        bad_rev = self.changed_message(grant, AUTHORITY, lambda w: w["event"]["payload"].update(revision_seq=99))
        offline = grant.with_suffix(".offline")
        grant.rename(offline)

        res = self.api(WORKER, "/execution/sync", {}, expected=422)
        self.assertTrue(res.get("degraded"), res)
        self.assertEqual(len(res["errors"]), 6, res)
        self.assertEqual(res.get("dead_letter_count"), 6, res)
        self.assertFalse(self.l3_snapshot()["groups"])
        for p in (spoof, bad_scope, bad_project, bad_spec, bad_channel, bad_rev):
            p.unlink(missing_ok=True)
        offline.rename(grant)

        # 3. Valid E1 accepted by L3 & acked
        res = self.api(WORKER, "/execution/sync", {})
        self.assertEqual((res["received"], res["errors"]), (1, []), res)
        self.assertIn(BOOT, self.l3_snapshot()["groups"])

        # 4. L3 produces TECH-001, builds candidate, and delivers E8 package (with ArtifactBlobStore external refs)
        self.l3_produce(BOOT, "TECH-001")
        self.l3_act("candidate", BOOT)
        self.l3_act("deliver", BOOT)
        self.assertEqual(self.api(WORKER, "/execution/sync", {})["pending"], 1)

        # 5. Tampered E8 deliveries MUST be rejected by L2
        delivery = self.message(WORKER, "task_package_delivered")
        bad_hash = self.changed_message(delivery, WORKER, lambda w: w["event"]["payload"].update(package_sha256="0" * 64))
        bad_auth = self.changed_message(
            delivery, WORKER, lambda w: w["event"]["payload"].update(authorization_id=str(uuid4()))
        )
        corrupt = self.changed_message(
            delivery,
            WORKER,
            lambda w: w["attachment"]["artifacts"]["TECH-001"]["files"][0].update(
                {"text": "tampered", "storage_ref": ""}
            ),
        )
        offline_del = delivery.with_suffix(".offline")
        delivery.rename(offline_del)

        l2_sync = self.api(AUTHORITY, "/execution/sync", {})
        self.assertEqual(len(l2_sync["errors"]), 3, l2_sync)
        self.assertEqual(l2_sync["received_deliveries"], [])
        for p in (bad_hash, bad_auth, corrupt):
            p.unlink()
        offline_del.rename(delivery)

        # 6. Genuine E8 delivery received & acked by L2 (also test duplicate idempotency after L2 restart)
        ack_blocker = self.spool / AUTHORITY / "acks" / delivery.name
        ack_blocker.mkdir()
        base = self.l2_git_head()
        l2_sync_fail_ack = self.api(AUTHORITY, "/execution/sync", {})
        self.assertEqual(l2_sync_fail_ack["received_deliveries"], [BOOT])
        self.assertTrue(l2_sync_fail_ack["errors"])
        ack_blocker.rmdir()

        self.stop(AUTHORITY)
        self.start(AUTHORITY)
        l2_sync_dup = self.api(AUTHORITY, "/execution/sync", {})
        self.assertEqual((l2_sync_dup["received"], l2_sync_dup["duplicates"], l2_sync_dup["errors"]), (0, 1, []), l2_sync_dup)
        self.assertEqual(self.api(WORKER, "/execution/sync", {})["confirmed"], 1)

        # 7. Dirty L2 main workspace -> TECH_REJECTED (PROJECT_DIRTY), main untouched
        dirty = self.root / AUTHORITY / "workspace" / PROJECT / "untracked.txt"
        dirty.write_text("dirty test\n", encoding="utf-8")
        rej = self.api(AUTHORITY, "/execution/receive", {"group_id": BOOT})
        self.assertEqual(rej["verdict"], "TECH_REJECTED")
        self.assertEqual(rej["failure"]["code"], "PROJECT_DIRTY")
        self.assertEqual(self.l2_git_head(), base)

        l3_rej = self.api(WORKER, "/execution/sync", {})
        self.assertEqual((l3_rej["received"], l3_rej["errors"]), (1, []), l3_rej)
        self.assertEqual(self.l3_group(BOOT)["delivery"]["status"], "TECH_REJECTED")

        # 8. Clean workspace -> TECH_ACCEPTED (injects authoritative scenario_replay.mjs), main still at base
        dirty.unlink()
        acc = self.api(AUTHORITY, "/execution/receive", {"group_id": BOOT})
        self.assertEqual(acc["verdict"], "TECH_ACCEPTED", acc)
        # mock 模式的技术接收必须带明确 mock 标记，且构建冒烟未真实执行（NOT_RUN）。
        self.assertEqual(acc.get("verification_mode"), "mock", acc)
        self.assertEqual((acc.get("build_smoke") or {}).get("result"), "NOT_RUN", acc)
        self.assertEqual((acc.get("build_smoke") or {}).get("run_mode"), "NONE", acc)
        self.assertEqual(
            ((acc.get("build_smoke") or {}).get("evidence") or {}).get("reason"),
            "mock_mode_skipped_real_build_smoke",
            acc,
        )
        self.assertIn("game/tools/scenario_replay.mjs", acc["tree_files"])
        self.assertEqual(self.l2_git_head(), base)

        l3_acc = self.api(WORKER, "/execution/sync", {})
        self.assertEqual((l3_acc["received"], l3_acc["errors"]), (1, []), l3_acc)
        self.assertEqual(self.l3_group(BOOT)["delivery"]["status"], "TECH_ACCEPTED")

        # 9. Human milestone activation -> fast-forwards L2 main, L2 dispatches M01, L3 syncs after restart
        act = self.api(AUTHORITY, "/execution/activate", {"group_id": BOOT})
        self.assertEqual(act["status"], "MILESTONE_ACTIVE")
        self.assertEqual(self.l2_git_head(), acc["candidate_commit"])

        disp2 = self.dispatch(AUTHORITY, {"group_id": FIRST})
        self.assertEqual(disp2["dispatched_groups"], [FIRST])

        self.stop(WORKER)
        self.start(WORKER)
        l3_final = self.api(WORKER, "/execution/sync", {})
        self.assertEqual((l3_final["received"], l3_final["errors"]), (2, []), l3_final)
        self.assertEqual(self.l3_group(BOOT)["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertIn(FIRST, self.l3_snapshot()["groups"])
        self.assertTrue(self.l3_group(FIRST)["items"]["SYS-001"]["can_claim"])


if __name__ == "__main__":
    unittest.main()

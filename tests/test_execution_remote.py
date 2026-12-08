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

from orchestrator.execution_remote import payload_bytes

ROOT = Path(__file__).resolve().parents[1]
PROJECT, SPEC = "xiyou-nverguo", "v1.0.0"
FIRST, SECOND = "TG-GDD-M01-PILOT", "TG-GDD-M02-PILOT"
AUTHORITY, WORKER = "orchestrator", "execution"


class RemoteExecutionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="se-e1-e8-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.spool = self.root / "spool"
        self.keys = {role: secrets.token_hex(32) for role in (AUTHORITY, WORKER)}
        channel_id = uuid4().hex
        self.ports = {}
        self.processes = {}
        for role, peer in [(AUTHORITY, WORKER), (WORKER, AUTHORITY)]:
            config = {
                "state_root": str(self.root / role / "state"),
                "workspace_root": str(self.root / role / "workspace"),
                "execution_remote": {
                    "role": role, "project_id": PROJECT, "spec_version": SPEC, "directory": str(self.spool),
                    "channel_id": channel_id,
                    "send_key_env": f"TEST_REMOTE_{role.upper()}", "receive_key_env": f"TEST_REMOTE_{peer.upper()}",
                },
            }
            (self.root / f"{role}.json").write_text(json.dumps(config), encoding="utf-8")
        self.addCleanup(self.stop_all)
        self.start(AUTHORITY)
        self.start(WORKER)

    def start(self, role):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.ports[role] = sock.getsockname()[1]
        log = self.root / f"{role}.log"
        env = {**os.environ, **{f"TEST_REMOTE_{name.upper()}": key for name, key in self.keys.items()}}
        with log.open("wb") as stream:
            process = subprocess.Popen(
                [sys.executable, "-B", "app.py", "--mock", "--execution-demo", "--config",
                 str(self.root / f"{role}.json"), "--port", str(self.ports[role])],
                cwd=ROOT, env=env, stdout=stream, stderr=stream,
            )
        self.processes[role] = process
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and process.poll() is None:
            try:
                self.snapshot(role)
                return
            except (URLError, OSError):
                time.sleep(0.05)
        self.fail(log.read_text(encoding="utf-8", errors="replace"))

    def stop(self, role):
        process = self.processes.pop(role)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def stop_all(self):
        for role in list(self.processes):
            self.stop(role)

    def api(self, role, suffix, body=None, expected=200):
        path = suffix if suffix.startswith("/api/") else f"/api/projects/{PROJECT}{suffix}"
        url = f"http://127.0.0.1:{self.ports[role]}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            response = urlopen(Request(url, data, {"Content-Type": "application/json"}), timeout=30)
        except HTTPError as exc:
            response = exc
        with response:
            payload = json.load(response)
            self.assertEqual(response.code, expected, payload)
        return payload

    def snapshot(self, role):
        return self.api(role, "/execution")

    def group(self, role, gid=FIRST):
        return self.snapshot(role)["groups"][gid]

    def act(self, role, action, expected=200, **values):
        group = self.snapshot(role)["groups"].get(values.get("group_id", FIRST))
        body = {"command_id": str(uuid4()), "spec_version": SPEC}
        if group:
            body.update(authorization_id=group["manifest"]["authorization_id"], expected_revision=group["state_revision"])
            if group["candidate"]:
                body.update(candidate_id=group["candidate"]["candidate_id"], package_sha256=group["candidate"]["package_sha256"])
            if group["delivery"]:
                body.update(integration_commit=group["delivery"].get("candidate_commit"),
                            integration_base=group["delivery"].get("integration_base"))
        return self.api(role, f"/execution/{action}", {**body, **values}, expected=expected)

    def sync(self, role):
        return self.api(role, "/execution/sync", {})

    def produce(self, tid):
        item = self.group(WORKER)["items"][tid]
        self.act(WORKER, "claim", task_id=tid, expected_revision=item["state_revision"])
        item = self.group(WORKER)["items"][tid]
        self.act(WORKER, "submit", task_id=tid, expected_revision=item["state_revision"],
                 generation=item["claim"]["generation"], claim_token=item["claim"]["token"])
        item = self.group(WORKER)["items"][tid]
        if item["state"] == "PENDING_GOD":
            artifact = item["artifact"]
            self.act(WORKER, "approve", task_id=tid, expected_revision=item["state_revision"],
                     artifact_version=artifact["version"], sha256=artifact["sha256"])

    def git_head(self, role):
        workspace = self.root / role / "workspace" / PROJECT
        return subprocess.check_output(["git", "-C", str(workspace), "rev-parse", "refs/heads/main"], text=True).strip()

    def message(self, role, event_type):
        for path in sorted((self.spool / role / "messages").glob("*.json"), reverse=True):
            if json.loads(path.read_bytes())["event"]["event_type"] == event_type:
                return path
        self.fail(f"No {event_type} from {role}")

    def changed_message(self, path, role, mutate, *, signed=True):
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

    def test_two_app_processes_verify_authorization_receive_and_recover(self):
        for role in (AUTHORITY, WORKER):
            self.api(role, "/api/settings/workers", {"force_mock": False}, expected=400)
            self.api(role, "/api/settings/workers/test", {"adapter": "api"}, expected=400)
        self.api(AUTHORITY, "/gates/G1/decision", {"option": "confirm"})
        self.api(AUTHORITY, "/wave", {})
        self.api(WORKER, "/gates/G1/decision", {"option": "confirm"}, expected=400)
        self.act(WORKER, "dispatch", expected=409, group_id=FIRST)
        self.act(AUTHORITY, "dispatch", expected=409, group_id=SECOND)
        self.act(AUTHORITY, "dispatch", group_id=FIRST)
        self.act(AUTHORITY, "claim", expected=409, task_id="SYS-001")
        self.assertFalse(self.snapshot(WORKER)["groups"])
        self.assertEqual(self.sync(AUTHORITY)["pending"], 1)
        grant = self.message(AUTHORITY, "group_dispatched")
        original = grant.read_bytes()
        grant.unlink()
        self.assertEqual(self.sync(AUTHORITY)["pending"], 1)
        self.assertEqual(grant.read_bytes(), original)
        spoof = self.changed_message(grant, AUTHORITY, lambda w: None, signed=False)
        bad_scope = self.changed_message(grant, AUTHORITY,
                                         lambda w: w["attachment"]["write_scopes"].update({"SYS-001": ["game/"]}))
        bad_project = self.changed_message(grant, AUTHORITY, lambda w: w["event"].update(project_id="different"))
        bad_spec = self.changed_message(grant, AUTHORITY, lambda w: w["event"].update(spec_version="v0"))
        bad_channel = self.changed_message(grant, AUTHORITY, lambda w: w.update(channel_id="old-channel"))
        bad_revision = self.changed_message(grant, AUTHORITY, lambda w: w["event"]["payload"].update(revision_seq=0))
        # Keep the genuine E1 out of sight while checking invalid grants.
        offline = grant.with_suffix(".offline")
        grant.rename(offline)
        result = self.sync(WORKER)
        self.assertEqual(len(result["errors"]), 6, result)
        self.assertFalse(self.snapshot(WORKER)["groups"])
        self.assertFalse(list((self.spool / WORKER / "acks").glob("*.json")))
        for path in (spoof, bad_scope, bad_project, bad_spec, bad_channel, bad_revision):
            path.unlink()
        offline.rename(grant)
        result = self.sync(WORKER)
        self.assertEqual(result["received"], 1, result)
        self.assertEqual(self.sync(AUTHORITY)["confirmed"], 1)
        self.assertEqual(self.group(AUTHORITY)["manifest"], self.group(WORKER)["manifest"])

        for tid in ("SYS-001", "NAR-001", "SYS-LND-NAR-001"):
            self.produce(tid)
        self.act(WORKER, "candidate")
        self.act(WORKER, "deliver")
        self.act(WORKER, "revoke", expected=409, task_id="NAR-001")
        self.act(WORKER, "receive", expected=409)
        self.act(AUTHORITY, "receive", expected=409)
        self.assertEqual(self.sync(WORKER)["pending"], 1)
        delivery = self.message(WORKER, "task_package_delivered")
        bad_hash = self.changed_message(delivery, WORKER,
                                        lambda w: w["event"]["payload"].update(package_sha256="0" * 64))
        corrupt = self.changed_message(delivery, WORKER,
                                       lambda w: w["attachment"]["artifacts"]["SYS-001"]["files"][0].update(text="corrupt"))
        bad_auth = self.changed_message(delivery, WORKER,
                                        lambda w: w["event"]["payload"].update(authorization_id=str(uuid4())))
        offline = delivery.with_suffix(".offline")
        delivery.rename(offline)
        rejected = self.sync(AUTHORITY)
        self.assertEqual(len(rejected["errors"]), 3, rejected)
        self.assertIsNone(self.group(AUTHORITY)["delivery"])
        bad_hash.unlink()
        corrupt.unlink()
        bad_auth.unlink()
        offline.rename(delivery)

        # A blocked ack path forces failure after the receiver transaction commits.
        ack = self.spool / AUTHORITY / "acks" / delivery.name
        ack.mkdir()
        base = self.git_head(AUTHORITY)
        self.assertTrue(self.sync(AUTHORITY)["errors"])
        self.assertEqual(self.group(AUTHORITY)["delivery"]["status"], "DELIVERED")
        self.assertEqual(self.sync(WORKER)["confirmed"], 0)
        ack.rmdir()
        self.stop(AUTHORITY)
        self.start(AUTHORITY)
        sync = self.sync(AUTHORITY)
        self.assertEqual((sync["received"], sync["duplicates"], sync["errors"]), (0, 1, []))
        self.assertEqual(self.sync(WORKER)["confirmed"], 1)
        events = self.api(AUTHORITY, "/execution/events")["events"]
        self.assertEqual(sum(e["event_type"] == "task_package_delivered" for e in events), 1)

        dirty = self.root / AUTHORITY / "workspace" / PROJECT / "untracked.txt"
        dirty.write_text("temporary dirty workspace test", encoding="utf-8")
        self.act(AUTHORITY, "receive")
        self.assertEqual(self.group(AUTHORITY)["delivery"]["status"], "TECH_REJECTED")
        self.sync(AUTHORITY)
        rejected = self.sync(WORKER)
        self.assertEqual((rejected["received"], rejected["errors"]), (1, []), rejected)
        self.assertEqual(self.group(WORKER)["delivery"]["failure"]["code"], "PROJECT_DIRTY")
        self.act(AUTHORITY, "activate", expected=409)
        self.assertEqual(self.git_head(AUTHORITY), base)
        dirty.unlink()
        self.act(AUTHORITY, "receive")
        receipt = self.group(AUTHORITY)["delivery"]
        self.assertEqual(receipt["status"], "TECH_ACCEPTED", receipt)
        self.assertEqual(next(c["result"] for c in receipt["verification"] if c["check_id"] == "PROJECT.BUILD"), "NOT_RUN")
        self.assertEqual(self.git_head(AUTHORITY), base)
        self.sync(AUTHORITY)
        self.assertEqual(self.sync(WORKER)["received"], 1)
        self.assertEqual(self.group(WORKER)["delivery"]["status"], "TECH_ACCEPTED")
        self.act(AUTHORITY, "dispatch", expected=409, group_id=SECOND)
        self.act(WORKER, "activate", expected=409)
        remote_base = self.git_head(WORKER)
        self.act(AUTHORITY, "activate")
        self.assertEqual(self.git_head(AUTHORITY), receipt["candidate_commit"])
        self.sync(AUTHORITY)
        active = self.message(AUTHORITY, "project_review_result")
        stale = self.changed_message(active, AUTHORITY,
                                      lambda w: w["event"]["payload"].update(integration_base="0" * 40))
        offline = active.with_suffix(".offline")
        active.rename(offline)
        self.assertTrue(self.sync(WORKER)["errors"])
        self.assertEqual(self.group(WORKER)["delivery"]["status"], "TECH_ACCEPTED")
        stale.unlink()
        offline.rename(active)
        self.act(AUTHORITY, "dispatch", group_id=SECOND)
        self.sync(AUTHORITY)
        self.stop(WORKER)
        self.start(WORKER)
        result = self.sync(WORKER)
        self.assertEqual((result["received"], result["errors"]), (2, []), result)
        self.assertEqual(self.group(WORKER)["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertEqual(self.git_head(WORKER), remote_base)
        self.assertTrue(self.group(WORKER, SECOND)["items"]["SYS-002"]["can_claim"])
        self.assertEqual(self.sync(WORKER)["received"], 0)

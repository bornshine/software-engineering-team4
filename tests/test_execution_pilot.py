"""Independent L3 Execution Plane state-machine & template test suite (zero orchestrator imports)."""

from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from unittest.mock import patch
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import yaml

from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import compute_file_sha256
from se_contracts.schemas import OrchestratorError, TaskStatus
from se_contracts.write_scope import is_path_allowed

from execution_plane.config import ExecutionTemplate
from execution_plane.plan import build_execution_plan
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/handoff/xiyou-nverguo/v1.0.0"
XIYOU_TPL = ROOT / "examples/execution/xiyou.yaml"
XIYOU_V2_TPL = ROOT / "examples/execution/xiyou_v2_full.yaml"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
SYS, NAR, LAND = "SYS-001", "NAR-001", "SYS-LND-NAR-001"
FIRST, SECOND = "TG-GDD-M01-PILOT", "TG-GDD-M02-PILOT"


class ExecutionPilotTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="se-l3-pilot-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config: dict = {
            "state_root": str(self.root / "state"),
            "execution_templates": [str(XIYOU_TPL)],
        }
        self.group_id: str | None = FIRST
        self.rt = self.new_runtime()
        sess = self.rt.load_handoff(FIXTURE)
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40

    def new_runtime(self, cfg: dict | None = None) -> StandaloneExecutionRuntime:
        return StandaloneExecutionRuntime(cfg or self.config, base_dir=ROOT, force_mock=True)

    @contextmanager
    def http_client(self):
        with ExecutionHTTPServer(("127.0.0.1", 0), self.rt, ROOT / "frontend") as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(path: str, body: dict | None = None):
                url = f"http://127.0.0.1:{server.server_port}/execution/api/projects/{PROJECT}{path}"
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"} if data is not None else {}
                try:
                    response = urlopen(Request(url, data=data, headers=headers), timeout=15)
                except HTTPError as exc:
                    response = exc
                with response:
                    return response.code, json.load(response)

            try:
                yield request
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def group(self, gid: str | None = None) -> dict | None:
        snap = self.rt.get_snapshot(PROJECT)
        target = gid or self.group_id
        return snap["groups"].get(target) if target else snap.get("group")

    def cmd(self, action: str, gid: str | None = None, **values) -> dict:
        target = gid or self.group_id
        grp = self.group(target)
        body: dict = {"command_id": str(uuid4()), "spec_version": SPEC}
        if target:
            body["group_id"] = target
        if grp:
            body["authorization_id"] = grp["manifest"]["authorization_id"]
            if "expected_revision" not in values:
                body["expected_revision"] = grp["state_revision"]
            if grp.get("candidate"):
                body.setdefault("candidate_id", grp["candidate"]["candidate_id"])
                body.setdefault("package_sha256", grp["candidate"]["package_sha256"])
        body.update(values)
        return self.rt.apply_command(PROJECT, action, body)

    def produce(self, tid: str, gid: str | None = None, *, approve: bool = False) -> None:
        item = self.group(gid)["items"][tid]
        self.cmd("claim", gid, task_id=tid, expected_revision=item["state_revision"])
        item = self.group(gid)["items"][tid]
        self.cmd(
            "submit",
            gid,
            task_id=tid,
            expected_revision=item["state_revision"],
            generation=item["claim"]["generation"],
            claim_token=item["claim"]["token"],
        )
        if approve:
            item = self.group(gid)["items"][tid]
            art = item["artifact"]
            self.cmd(
                "approve",
                gid,
                task_id=tid,
                expected_revision=item["state_revision"],
                artifact_version=art["version"],
                sha256=art["sha256"],
            )

    def drift_baseline(self):
        self.rt._sessions[PROJECT].contract_sha256["registry"] = "b" * 64
        group = self.group()
        self.assertFalse(group["mutable"])
        self.assertFalse(group["baseline_matches"])
        return dict(old_baseline=group["baseline"], new_baseline=group["current_baseline"],
                    confirm_rebind=True, reason="运营核对注册表修复")

    def test_rebind_requires_human_confirmation_and_pinned_baselines(self):
        self.cmd("dispatch")
        binding = self.drift_baseline()
        for change in ({"confirm_rebind": 1}, {"approval_mode": "auto"}, {"reason": " "},
                       {"old_baseline": "stale"}, {"new_baseline": "stale"}, {"expected_revision": -1}):
            with self.subTest(change=change), self.assertRaises(OrchestratorError):
                self.cmd("rebind_baseline", **(binding | change))
        self.assertEqual(self.group()["baseline"], binding["old_baseline"])
        group = self.group()
        body = dict(binding, command_id=str(uuid4()), spec_version=SPEC, group_id=FIRST,
                    authorization_id=group["manifest"]["authorization_id"],
                    expected_revision=group["state_revision"])
        with self.assertRaisesRegex(OrchestratorError, "本机"):
            self.rt.apply_command(PROJECT, "rebind_baseline", body, allow_live=False)
        self.rt.apply_command(PROJECT, "rebind_baseline", body)
        self.assertTrue(self.rt.apply_command(PROJECT, "rebind_baseline", body)["replayed"])
        self.assertTrue(self.group()["mutable"])
        self.produce(SYS)

    def test_resolve_rebind_atomic_and_audited(self):
        self.cmd("dispatch")
        self.produce(SYS)
        self.produce(NAR, approve=True)
        self.produce(LAND)
        self.cmd("candidate")
        self.cmd("rejectpackage", reason="需核对")
        group = self.group()
        binding = self.drift_baseline()
        review = dict(review_id=group["pending_review"]["review_id"], scope="merge_itself")
        with self.assertRaises(OrchestratorError):
            self.cmd("resolve", **review, reason="重打包")
        with self.assertRaises(OrchestratorError):
            self.cmd("rebind_baseline", **binding)
        with self.assertRaises(OrchestratorError):
            self.cmd("resolve", **binding, **(review | {"review_id": "stale"}))
        self.assertEqual(self.group()["baseline"], binding["old_baseline"])
        self.cmd("resolve", **binding, **review)
        result = self.group()
        self.assertEqual(result["baseline"], binding["new_baseline"])
        self.assertIsNone(result["candidate"])
        self.assertIsNone(result["pending_review"])
        event, = [e for e in result["timeline"] if e["event_type"] == "baseline_rebound"]
        self.assertEqual(event["emitted_by"], "human_director")
        for field in ("old_baseline", "new_baseline", "reason"):
            self.assertEqual(event["payload"][field], binding[field])
        self.cmd("candidate")
        self.assertNotEqual(self.group()["candidate"]["package_sha256"], group["candidate"]["package_sha256"])

    def mark_remote_grant(self):
        service = self.rt.service
        key = (PROJECT, SPEC)
        context = service._remote_context(self.rt._sessions[PROJECT])
        with closing(service._connect()) as db, db:
            plan = service._load(db, key)
            plan["dispatched"][FIRST].update(remote_context_sha256=context, v2_remote_grant=True)
            service._save(db, key, plan)
        return context

    def test_remote_resolve_rebind(self):
        self.cmd("dispatch")
        self.produce(SYS)
        self.produce(NAR, approve=True)
        self.produce(LAND)
        self.cmd("candidate")
        self.cmd("rejectpackage", reason="需核对")
        old_context = self.mark_remote_grant()
        with patch.object(self.rt.service, "remote_role", return_value="execution"):
            binding = self.drift_baseline()
            before = self.group()
            review = dict(review_id=before["pending_review"]["review_id"], scope="merge_itself")
            with self.assertRaises(OrchestratorError):
                self.cmd("resolve", **binding, **(review | {"review_id": "stale"}))
            self.assertEqual(self.group()["remote_context_sha256"], old_context)
            self.cmd("resolve", **binding, **review)
            after = self.group()
            self.assertTrue(after["baseline_matches"])
            self.assertIsNone(after["pending_review"])
            self.assertEqual(after["manifest"], before["manifest"])
            event, = [e for e in after["timeline"] if e["event_type"] == "baseline_rebound"]
            self.assertEqual(event["emitted_by"], "human_director")
            payload = event["payload"]
            self.assertEqual(payload["authorization_id"], before["manifest"]["authorization_id"])
            self.assertEqual(payload["old_remote_context_sha256"], old_context)
            self.assertEqual(payload["new_remote_context_sha256"], after["remote_context_sha256"])
            self.cmd("candidate")

    def test_remote_direct_rebind_requires_execution_owner(self):
        self.cmd("dispatch")
        self.mark_remote_grant()
        binding = self.drift_baseline()
        with self.assertRaisesRegex(OrchestratorError, "执行端"):
            self.cmd("rebind_baseline", **binding)
        with patch.object(self.rt.service, "remote_role", return_value="execution"):
            with patch.object(self.rt.service, "integration_owner", "orchestrator"):
                with self.assertRaisesRegex(OrchestratorError, "角色"):
                    self.cmd("rebind_baseline", **binding)
            with self.assertRaises(OrchestratorError):
                self.cmd("rebind_baseline", approval_mode="auto", **binding)
            self.cmd("rebind_baseline", **binding)
            self.assertTrue(self.group()["mutable"])

    def test_1_dispatch_produce_approve_candidate_deliver_lifecycle(self) -> None:
        self.cmd("dispatch", FIRST)
        grp = self.group(FIRST)
        self.assertIsNotNone(grp)
        self.assertTrue(grp["items"][SYS]["can_claim"])
        self.assertTrue(grp["items"][NAR]["can_claim"])
        self.assertFalse(grp["items"][LAND]["can_claim"])

        self.produce(SYS)
        self.produce(NAR)
        # NAR requires god approval before landing item becomes claimable
        self.assertEqual(self.group(FIRST)["items"][NAR]["state"], "PENDING_GOD")
        self.assertFalse(self.group(FIRST)["items"][LAND]["can_claim"])

        nar_item = self.group(FIRST)["items"][NAR]
        self.cmd(
            "approve",
            FIRST,
            task_id=NAR,
            expected_revision=nar_item["state_revision"],
            artifact_version=nar_item["artifact"]["version"],
            sha256=nar_item["artifact"]["sha256"],
        )
        self.assertTrue(self.group(FIRST)["items"][LAND]["can_claim"])

        self.produce(LAND)
        self.cmd("candidate", FIRST)
        self.assertIsNotNone(self.group(FIRST)["candidate"])

        self.cmd("deliver", FIRST)
        self.assertEqual(self.group(FIRST)["delivery"]["status"], "DELIVERED")
        # After delivery, revoke is forbidden
        with self.assertRaises(OrchestratorError):
            self.cmd("revoke", FIRST, task_id=NAR)

    def test_2_v2_template_supports_bootstrap_and_pure_non_sys_media_group(self) -> None:
        cfg = {"state_root": str(self.root / "state_v2"), "execution_templates": [str(XIYOU_V2_TPL)]}
        rt = self.new_runtime(cfg)
        rt.load_handoff(FIXTURE)
        snap = rt.get_snapshot(PROJECT)
        plan_groups = {g["group_id"]: g for g in snap["plan"]["groups"]}
        self.assertIn("TG-BOOTSTRAP-TECH", plan_groups)
        self.assertEqual(plan_groups["TG-BOOTSTRAP-TECH"]["group_kind"], "bootstrap")
        self.assertIn("TG-GDD-M01-MEDIA", plan_groups)
        self.assertEqual(set(plan_groups["TG-GDD-M01-MEDIA"]["task_ids"]), {"ART-001", "AUD-001"})
        # Dispatching bootstrap group works cleanly
        rt.apply_command(
            PROJECT,
            "dispatch",
            {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": "TG-BOOTSTRAP-TECH"},
        )
        boot = rt.get_snapshot(PROJECT)["groups"]["TG-BOOTSTRAP-TECH"]
        self.assertTrue(boot["items"]["TECH-001"]["can_claim"])

    def test_3_template_preflight_rejects_illegal_graph_and_write_scope(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        session = self.rt._sessions[PROJECT]
        bad_scope = ExecutionTemplate.model_validate(
            {
                "schema_version": "execution-template/v1",
                "project_id": PROJECT,
                "spec_versions": [SPEC],
                "groups": [
                    {
                        "group_id": "TG-BAD",
                        "checkpoint": "M1",
                        "items": [{"task_id": "SYS-001", "rigidity": "AUTO", "write_scope": ["contracts/"]}],
                    }
                ],
            }
        )
        with self.assertRaises(OrchestratorError):
            build_execution_plan(session, bundle, template=bad_scope)

        bad_cycle = ExecutionTemplate.model_validate(
            {
                "schema_version": "execution-template/v1",
                "project_id": PROJECT,
                "spec_versions": [SPEC],
                "groups": [
                    {
                        "group_id": "TG-A",
                        "checkpoint": "M1",
                        "depends_on": ["TG-B"],
                        "items": [{"task_id": "SYS-001", "rigidity": "AUTO"}],
                    },
                    {
                        "group_id": "TG-B",
                        "checkpoint": "M2",
                        "depends_on": ["TG-A"],
                        "items": [{"task_id": "SYS-002", "rigidity": "AUTO"}],
                    },
                ],
            }
        )
        with self.assertRaises(OrchestratorError):
            build_execution_plan(session, bundle, template=bad_cycle)

    def test_4_concurrent_cas_claim_race_and_capacity_limits(self) -> None:
        cfg = {
            "state_root": str(self.root / "state_cap"),
            "execution_templates": [str(XIYOU_TPL)],
            "execution_capacity": {"total": 1, "system": 1, "narrative": 1},
        }
        rt = self.new_runtime(cfg)
        sess = rt.load_handoff(FIXTURE)
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
        rt.apply_command(PROJECT, "dispatch", {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": FIRST})
        grp = rt.get_snapshot(PROJECT)["groups"][FIRST]
        auth = grp["manifest"]["authorization_id"]
        sys_rev = grp["items"][SYS]["state_revision"]

        def try_claim():
            try:
                rt.apply_command(
                    PROJECT,
                    "claim",
                    {
                        "command_id": str(uuid4()),
                        "spec_version": SPEC,
                        "group_id": FIRST,
                        "authorization_id": auth,
                        "task_id": SYS,
                        "expected_revision": sys_rev,
                    },
                )
                return "OK"
            except OrchestratorError:
                return "CONFLICT"

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: try_claim(), range(4)))
        self.assertEqual(results.count("OK"), 1, results)
        self.assertEqual(results.count("CONFLICT"), 3, results)

        # Max active claims == 1 blocks NAR claim while SYS is active
        nar_rev = rt.get_snapshot(PROJECT)["groups"][FIRST]["items"][NAR]["state_revision"]
        with self.assertRaises(OrchestratorError):
            rt.apply_command(
                PROJECT,
                "claim",
                {
                    "command_id": str(uuid4()),
                    "spec_version": SPEC,
                    "group_id": FIRST,
                    "authorization_id": auth,
                    "task_id": NAR,
                    "expected_revision": nar_rev,
                },
            )

    def test_5_candidate_revocation_invalidates_landing_and_rework_thresholds(self) -> None:
        self.cmd("dispatch", FIRST)
        self.produce(SYS)
        self.produce(NAR, approve=True)
        self.produce(LAND)
        self.cmd("candidate", FIRST)
        self.assertIsNotNone(self.group(FIRST)["candidate"])

        # Revoke NAR -> candidate cleared, LAND invalidated back to QUEUED
        nar_item = self.group(FIRST)["items"][NAR]
        self.cmd(
            "revoke",
            FIRST,
            task_id=NAR,
            expected_revision=nar_item["state_revision"],
            artifact_version=nar_item["artifact"]["version"],
            sha256=nar_item["artifact"]["sha256"],
            reason="重做对白风格",
        )
        grp = self.group(FIRST)
        self.assertIsNone(grp["candidate"])
        self.assertEqual(grp["items"][NAR]["state"], "PENDING_GOD")
        self.assertEqual(grp["items"][LAND]["state"], "QUEUED")

    def test_6_write_scope_segment_safety_and_http_routes(self) -> None:
        self.assertTrue(is_path_allowed("game/src/systems/sys-001/a.ts", ["game/src/systems/sys-001/"]))
        self.assertFalse(is_path_allowed("game/src/systems/sys-0010/a.ts", ["game/src/systems/sys-001/"]))
        self.assertFalse(is_path_allowed("../outside.txt", ["game/"]))

        self.cmd("dispatch", FIRST)
        with self.http_client() as req:
            code, snap = req("/execution")
            self.assertEqual(code, 200)
            self.assertIn(FIRST, snap["groups"])

            code, checks = req("/execution/checks")
            self.assertEqual(code, 200)
            self.assertEqual(len(checks["config"]["checks"]), 27)

            code, events = req("/execution/events")
            self.assertEqual(code, 200)
            self.assertTrue(events["events"])


if __name__ == "__main__":
    unittest.main()

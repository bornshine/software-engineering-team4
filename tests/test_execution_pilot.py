from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import yaml

from orchestrator.engine import OrchestratorEngine
from orchestrator.dag_builder import build_task_graph
from orchestrator.execution_config import ExecutionTemplate
from orchestrator.execution_integration import _git as integration_git, publish_package
from orchestrator.execution_plan import build_execution_plan
from orchestrator.handoff_loader import compute_file_sha256, load_handoff_bundle
from orchestrator.schemas import DecisionKind, OrchestratorError, ProjectState, TaskStatus
from orchestrator.server import OrchestratorHTTPServer
from orchestrator.workspace_manager import is_path_allowed

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/handoff/xiyou-nverguo/v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
SYS, NAR, LAND = "SYS-001", "NAR-001", "SYS-LND-NAR-001"
FIRST, SECOND = "TG-GDD-M01-PILOT", "TG-GDD-M02-PILOT"


class ExecutionPilotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="se-exec-test-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = {"state_root": str(root / "state"), "workspace_root": str(root / "workspace")}
        self.group_id = None
        self.engine = self.new_engine()
        self.engine.load_project(FIXTURE)

    def new_engine(self):
        return OrchestratorEngine(self.config, base_dir=ROOT, force_mock=True)

    @contextmanager
    def http_client(self):
        with OrchestratorHTTPServer(("127.0.0.1", 0), self.engine, ROOT / "frontend") as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(path, body=None):
                url = f"http://127.0.0.1:{server.server_port}/api/projects/{PROJECT}{path}"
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
                thread.join()

    def body(self, **values):
        group = self.group()
        authorization = {"authorization_id": group["manifest"]["authorization_id"]} if group else {}
        return {"command_id": str(uuid4()), "spec_version": self.engine.get_session(PROJECT).spec_version,
                **authorization, **values}

    def command(self, action, **values):
        return self.engine.apply_execution_command(PROJECT, action, self.body(**values))

    def start(self):
        self.engine.apply_gate_decision(PROJECT, "G1", "confirm")
        self.engine.run_wave(PROJECT)
        return self.command("dispatch")

    def group(self):
        state = self.engine.get_execution(PROJECT)
        return state["groups"][self.group_id] if self.group_id else state["group"]

    def plan_entry(self, group_id):
        return next(g for g in self.engine.get_execution(PROJECT)["plan"]["groups"] if g["group_id"] == group_id)

    def git_head(self):
        ok, head = self.engine.workspace_mgr.git_for(PROJECT)._run_git(["rev-parse", "HEAD"])
        self.assertTrue(ok)
        return head

    def start_demo(self):
        self.config["execution_demo"] = True
        self.engine = self.new_engine()
        self.start()

    def deliver(self, system=SYS, narrative=NAR, landing=LAND):
        self.produce(system)
        self.produce(narrative)
        self.command("approve", **self.decision_values(narrative))
        self.produce(landing)
        self.command("candidate", **self.group_values())
        self.command("deliver", **self.group_values())

    def receive_and_activate(self):
        self.command("receive", **self.group_values())
        receipt = self.group()["delivery"]
        self.assertEqual(receipt["status"], "TECH_ACCEPTED", receipt.get("failure"))
        self.command("activate", **self.group_values())
        self.assertEqual(self.group()["delivery"]["status"], "MILESTONE_ACTIVE")
        return receipt["candidate_commit"]

    def deliver_second(self, group_id=SECOND):
        self.command("dispatch", group_id=group_id)
        self.group_id = group_id
        self.deliver("SYS-002", "NAR-002", "SYS-LND-NAR-002")

    def delta_templates(self, edit_target=None):
        source = yaml.safe_load((ROOT / "examples/execution/xiyou.yaml").read_text(encoding="utf-8"))
        source["spec_versions"] = [SPEC]
        base = Path(self.config["state_root"]).parent
        path = base / "execution-source.yaml"
        path.write_text(json.dumps(source), encoding="utf-8")
        self.config["execution_templates"] = [str(path)]
        if edit_target is not None:
            source["spec_versions"] = ["v1.1.0"]
            edit_target(source["groups"])
            target = base / "execution-target.yaml"
            target.write_text(json.dumps(source), encoding="utf-8")
            self.config["execution_templates"].append(str(target))
        self.engine = self.new_engine()

    def advance_to_release(self):
        session = self.engine.run_until_settled(PROJECT)
        for task in session.tasks.values():
            if task.decision_kind == DecisionKind.SPOT_CHECK:
                self.engine.apply_gate_decision(PROJECT, "G2", "approve", target=task.task_id)
        session = self.engine.run_until_settled(PROJECT)
        self.assertEqual(session.project_state, ProjectState.AWAITING_RELEASE)

    def item(self, task_id):
        return self.group()["items"][task_id]

    def claim(self, task_id):
        return self.command("claim", task_id=task_id, expected_revision=self.item(task_id)["state_revision"])

    def submit(self, task_id):
        item = self.item(task_id)
        return self.command("submit", task_id=task_id, expected_revision=item["state_revision"],
                            generation=item["claim"]["generation"], claim_token=item["claim"]["token"])

    def produce(self, task_id):
        self.claim(task_id)
        return self.submit(task_id)

    def decision_values(self, task_id):
        item = self.item(task_id)
        return {"task_id": task_id, "expected_revision": item["state_revision"],
                "artifact_version": item["artifact"]["version"], "sha256": item["artifact"]["sha256"]}

    def group_values(self):
        group = self.group()
        result = {"expected_revision": group["state_revision"]}
        if group["candidate"]:
            result.update(candidate_id=group["candidate"]["candidate_id"],
                          package_sha256=group["candidate"]["package_sha256"])
        if group["delivery"]:
            result.update(integration_commit=group["delivery"].get("candidate_commit"),
                          integration_base=group["delivery"].get("integration_base"))
        return result

    def replan_body(self, upstream, follower, *, kind="task", operation="add"):
        plan = self.engine.get_execution(PROJECT)["plan"]
        return self.body(plan_revision=plan["revision_seq"], graph_sha256=plan["graph_sha256"],
                         upstream=upstream, downstream=follower, kind=kind, operation=operation)

    def template_policy(self):
        return {
            "schema_version": "execution-template/v1", "project_id": PROJECT, "spec_versions": [SPEC],
            "max_items_per_group": 5, "capacity": {"total": 1, "pending_review": 1},
            "budget": {"calls_cap": 30, "per_attempt_call_cap": 10},
            "groups": [
                {"group_id": "CORE", "checkpoint": "REVIEW-CORE", "items": [
                    {"task_id": SYS, "rigidity": "AUTO", "write_scope": ["game/src/systems/sys-001/", "game/tests/systems/sys-001/"]},
                ]},
                {"group_id": "MEDIA", "checkpoint": "REVIEW-MEDIA", "depends_on": ["CORE"],
                 "sample_rates": {"narrative": 0, "art": 100}, "sample_seed": 9, "items": [
                    {"task_id": "SYS-002", "rigidity": "AUTO"}, {"task_id": "NAR-002", "rigidity": "SAMPLE"},
                    {"task_id": "ART-002", "rigidity": "SAMPLE"},
                    {"task_id": "AUD-002", "rigidity": "AUTO", "landing": "required", "depends_on": ["NAR-002"]},
                ]},
            ],
        }

    def use_scoped_template(self, scope):
        policy = self.template_policy()
        policy["groups"][0]["items"][0]["write_scope"] = scope
        path = Path(self.config["state_root"]).parent / "scoped-execution.yaml"
        path.write_text(json.dumps(policy), encoding="utf-8")
        self.config["execution_templates"] = [str(path)]
        self.engine = self.new_engine()

    def test_review_p2_narrow_scope_omits_optional_mock_test_and_can_activate(self):
        self.use_scoped_template(["game/src/systems/sys-001/"])
        self.engine.load_project(FIXTURE)
        self.start()
        self.produce(SYS)
        artifact = self.item(SYS)["artifact"]
        implementation = "game/src/systems/sys-001/sys-001_system.json"
        self.assertEqual([entry["path"] for entry in artifact["files"]], [implementation])
        self.assertEqual(self.item(SYS)["state"], "APPROVED")
        self.command("candidate", **self.group_values())
        self.command("deliver", **self.group_values())
        self.receive_and_activate()
        root = self.engine.workspace_mgr.main_workspace(PROJECT)
        self.assertTrue((root / implementation).is_file())
        self.assertFalse((root / "game/tests/systems/sys-001/sys-001_unit.json").exists())

    def test_review_p2_scope_preflight_reports_required_mock_output_before_claim(self):
        self.use_scoped_template(["game/tests/systems/sys-001/"])
        before = self.engine.store.load_session(PROJECT)
        head = self.git_head()
        with self.assertRaisesRegex(OrchestratorError, "sys-001_system.json") as rejected:
            self.engine.load_project(FIXTURE)
        self.assertEqual(rejected.exception.code, "ERR_EXEC_CONFIG")
        self.assertEqual(rejected.exception.details, {
            "task_id": SYS, "missing_paths": ["game/src/systems/sys-001/sys-001_system.json"],
        })
        session = self.engine.store.load_session(PROJECT)
        self.assertEqual(session, before)
        self.assertEqual(self.git_head(), head)
        self.assertEqual(self.engine.execution.read_events(session, 0), [])
        with closing(sqlite3.connect(self.engine.execution.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM execution_plans").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM execution_commands").fetchone(), (0,))

    def test_review_p2_legacy_ownership_agrees_between_snapshot_and_dispatch_api(self):
        # Use the original orchestrator entry points to persist a real, already-produced task.
        self.engine.apply_gate_decision(PROJECT, "G1", "confirm")
        self.engine.run_wave(PROJECT, max_tasks=1)
        self.assertEqual(self.engine.run_wave(PROJECT, max_tasks=1), [SYS])
        self.assertFalse(self.engine.execution.database.exists())
        prior = self.engine.get_session(PROJECT).tasks[SYS]
        head = self.git_head()
        self.engine = self.new_engine()
        before = self.engine.store.load_session(PROJECT)
        with self.http_client() as request:
            status, data = request("/session")
            self.assertEqual(status, 200)
            self.assertEqual(data["session"]["last_event_seq"], before.last_event_seq)
            self.assertFalse(self.engine.execution.database.exists())
            self.assertEqual(self.engine.store.load_session(PROJECT), before)
            status, snapshot = request("/execution")
            self.assertEqual(status, 200)
            self.assertFalse(snapshot["can_dispatch"])
            self.assertTrue(all(not group["can_dispatch"] for group in snapshot["plan"]["groups"]))
            blocked = snapshot["plan"]["ownership_blocker"]
            self.assertEqual(blocked["task_ids"], [SYS])
            for target in (FIRST, SECOND, None):
                status, error = request("/execution/dispatch", {"spec_version": SPEC, "command_id": str(uuid4()),
                                                               "group_id": target})
                self.assertEqual(status, 409)
                self.assertEqual(error["message"], blocked["message"])
                self.assertEqual(error["details"]["task_ids"], [SYS])
            self.assertEqual(request("/execution")[1]["last_event_seq"], snapshot["last_event_seq"])
        self.assertEqual(self.engine.get_session(PROJECT).tasks[SYS], prior)
        self.assertEqual(self.git_head(), head)
        self.assertTrue(self.engine.run_wave(PROJECT, max_tasks=1))

    def test_review_p2_existing_plan_checks_ownership_per_undispatched_group(self):
        started = self.start()
        other = next(group for group in started["plan"]["groups"] if group["group_id"] == SECOND)
        self.assertTrue(other["can_dispatch"])
        session = self.engine.store.load_session(PROJECT)
        session.tasks["SYS-002"].state = TaskStatus.SUCCEEDED
        self.engine.store.save_session(session)
        snapshot = self.engine.get_execution(PROJECT)
        self.assertIsNone(snapshot["plan"]["ownership_blocker"])
        self.assertIn(FIRST, snapshot["groups"])
        blocked = next(group for group in snapshot["plan"]["groups"] if group["group_id"] == SECOND)
        self.assertEqual(blocked["status"], "OWNERSHIP_BLOCKED")
        self.assertFalse(blocked["can_dispatch"])
        for target in (SECOND, None):
            with self.assertRaises(OrchestratorError) as rejected:
                self.command("dispatch", group_id=target)
            self.assertEqual(rejected.exception.message, blocked["ownership_blocker"]["message"])
        self.assertEqual(self.engine.get_execution(PROJECT)["last_event_seq"], snapshot["last_event_seq"])

    def test_template_config_drives_pure_group_and_optional_content_acceptance(self):
        template_path = Path(self.config["state_root"]).parent / "policy.yaml"
        template_path.write_text(json.dumps(self.template_policy()), encoding="utf-8")
        self.config["execution_templates"] = [str(template_path)]
        self.engine = self.new_engine()
        self.start()
        self.assertEqual(self.group()["manifest"]["template"]["schema_version"], "execution-template/v1")
        self.assertEqual(set(self.group()["items"]), {SYS})
        self.assertEqual([row["discipline"] for row in self.group()["progress"]], ["system"])
        self.assertEqual(self.plan_entry("MEDIA")["blockers"], ["CORE"])
        self.produce(SYS)
        for action in ("candidate", "deliver", "receive", "activate"):
            self.command(action, **self.group_values())
        self.assertEqual(self.group()["delivery"]["milestone_id"], "REVIEW-CORE")
        self.assertEqual(self.plan_entry("MEDIA")["blockers"], [])
        self.command("dispatch", group_id="MEDIA")
        self.group_id = "MEDIA"
        self.assertEqual(len(self.group()["items"]), 5)
        self.assertNotIn("SYS-LND-NAR-002", self.group()["items"])
        self.assertFalse(self.item("AUD-002")["can_claim"])
        self.claim("SYS-002")
        with self.assertRaisesRegex(OrchestratorError, "项目领取容量"):
            self.claim("NAR-002")
        self.submit("SYS-002")
        self.produce("NAR-002")
        self.assertFalse(self.item("NAR-002")["sampled"])
        self.assertEqual(self.item("NAR-002")["state"], "APPROVED")
        self.produce("ART-002")
        self.assertTrue(self.item("ART-002")["sampled"])
        self.assertEqual(self.item("ART-002")["state"], "PENDING_GOD")
        with self.assertRaisesRegex(OrchestratorError, "项目待批容量"):
            self.claim("AUD-002")
        self.command("approve", **self.decision_values("ART-002"))
        self.produce("AUD-002")
        wav, = [file for file in self.item("AUD-002")["artifact"]["files"] if file["path"].endswith(".wav")]
        self.assertIn("二进制产物", wav["preview"])
        self.produce("SYS-LND-AUD-002")
        for action in ("candidate", "deliver"):
            self.command(action, **self.group_values())
        self.receive_and_activate()
        self.assertEqual(self.group()["delivery"]["milestone_id"], "REVIEW-MEDIA")
        root = self.engine.workspace_mgr.main_workspace(PROJECT)
        self.assertEqual(compute_file_sha256(root / wav["path"]), wav["sha256"])
        svg = next(file for file in self.item("ART-002")["artifact"]["files"] if file["path"].endswith(".svg"))
        self.assertEqual(compute_file_sha256(root / svg["path"]), svg["sha256"])
        self.assertEqual(self.engine.workspace_mgr.git_for(PROJECT)._run_git(["status", "--porcelain"]), (True, ""))
        self.assertEqual(self.engine.get_execution(PROJECT)["capacity"]["budget"]["calls_cap"], 30)

    def test_template_preflight_rejects_illegal_graph_and_write_scope(self):
        bundle = load_handoff_bundle(FIXTURE)
        graph = build_task_graph(bundle)
        for problem in ("cycle", "write_scope", "missing_system", "budget", "sample_rate", "denominator"):
            with self.subTest(problem=problem):
                data = self.template_policy()
                if problem == "cycle":
                    data["groups"][0]["depends_on"] = ["MEDIA"]
                elif problem == "write_scope":
                    data["groups"][0]["items"][0]["write_scope"] = ["game/"]
                elif problem == "missing_system":
                    data["groups"][1]["items"].pop(0)
                elif problem == "budget":
                    data["budget"]["calls_cap"] = True
                elif problem == "sample_rate":
                    data["groups"][1]["sample_rates"].pop("art")
                else:
                    data["max_items_per_group"] = 4
                with self.assertRaises((ValueError, OrchestratorError)):
                    config = ExecutionTemplate.model_validate(data)
                    build_execution_plan(self.engine.get_session(PROJECT), bundle, template=config)
        template_path = Path(self.config["state_root"]).parent / "duplicate.yaml"
        template_path.write_text("project_id: one\nproject_id: two\n", encoding="utf-8")
        self.config["execution_templates"] = [str(template_path)]
        with self.assertRaisesRegex(OrchestratorError, "重复项"):
            self.new_engine()
        self.assertEqual(graph.spec_version, self.engine.get_session(PROJECT).spec_version)

    def test_capacity_claim_race_restart_review_and_budget_backpressure(self):
        self.config["execution_capacity"] = {"total": 1, "pending_review": 1}
        self.start_demo()
        contender = self.new_engine()
        attempts = [self.body(task_id=tid, expected_revision=0) for tid in (SYS, NAR)]

        def claim_with(engine, body):
            try:
                return engine.apply_execution_command(PROJECT, "claim", body)
            except OrchestratorError as exc:
                self.assertIn("容量", exc.message)
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(claim_with, engine, body) for engine, body in zip([self.engine, contender], attempts)]
            results = [future.result() for future in results]
        self.assertEqual(sum(result is not None for result in results), 1)
        winner = next(body for body, result in zip(attempts, results) if result)
        self.engine = self.new_engine()
        state = self.engine.get_execution(PROJECT)
        self.assertEqual(state["capacity"]["slots"]["total"], {"used": 1, "limit": 1})
        replay = self.engine.apply_execution_command(PROJECT, "claim", winner)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["capacity"]["slots"]["total"]["used"], 1)
        self.submit(winner["task_id"])
        if winner["task_id"] != NAR:
            self.produce(NAR)
        wait = self.engine.get_execution(PROJECT)["capacity"]
        self.assertEqual(wait["pending_review"]["count"], 1)
        self.assertIsNotNone(wait["pending_review"]["oldest_seconds"])
        self.assertEqual(wait["slots"]["total"]["used"], 0)
        target = SYS if winner["task_id"] == NAR else LAND
        with self.assertRaisesRegex(OrchestratorError, "待批容量"):
            self.claim(target)
        self.command("approve", **self.decision_values(NAR))
        self.claim(target)
        session = self.engine.get_session(PROJECT)
        session.budget.calls_used = session.budget.calls_cap
        self.engine.store.save_session(session)
        after = self.submit(target)["capacity"]
        self.assertEqual(after["slots"]["total"]["used"], 0)
        self.assertTrue(after["budget"]["blocked"])
        self.assertEqual(after["mock_submissions"], 2 + int(winner["task_id"] == SYS))
        self.assertEqual(after["budget"]["external_calls_from_execution_mock"], 0)
        with self.assertRaisesRegex(OrchestratorError, "模型调用次数"):
            self.command("dispatch", group_id=SECOND)
        self.assertTrue(any(event["event_type"] == "exec_status" for event in
                            self.engine.execution.read_events(self.engine.get_session(PROJECT), 0)))

    def test_lowering_capacity_does_not_revoke_unexpired_claims(self):
        self.start_demo()
        self.claim(SYS)
        self.claim(NAR)
        self.config["execution_capacity"] = {"total": 1}
        self.engine = self.new_engine()
        self.assertEqual(self.engine.get_execution(PROJECT)["capacity"]["slots"]["total"], {"used": 2, "limit": 1})
        self.submit(NAR)
        self.submit(SYS)
        self.command("approve", **self.decision_values(NAR))
        self.claim(LAND)

    def test_runtime_replan_revokes_only_affected_claims_and_rejects_cycles_and_stale_cas(self):
        self.start_demo()
        original_dag = self.engine.get_session(PROJECT).edges
        self.claim(SYS)
        self.claim(NAR)
        item = self.item(NAR)
        old_submit = self.body(task_id=NAR, expected_revision=item["state_revision"],
                               generation=item["claim"]["generation"], claim_token=item["claim"]["token"])
        old_sys = self.item(SYS)["claim"]
        change = self.replan_body(SYS, NAR)
        obsolete = self.replan_body(NAR, SYS)
        revised = self.engine.apply_execution_command(PROJECT, "replan", change)
        self.assertEqual(revised["plan"]["revision_seq"], 2)
        self.assertEqual(revised["plan"]["last_revision"]["revoked_claim_ids"], [NAR])
        self.assertEqual(revised["plan"]["last_revision"]["retained_claim_ids"], [SYS])
        self.assertEqual(revised["capacity"]["slots"]["total"]["used"], 1)
        self.assertEqual(self.item(SYS)["claim"], old_sys)
        self.assertFalse(self.item(NAR)["can_claim"])
        self.assertEqual(self.engine.get_session(PROJECT).edges, original_dag)
        self.engine = self.new_engine()
        self.assertTrue(self.engine.apply_execution_command(PROJECT, "replan", change)["replayed"])
        with self.assertRaisesRegex(OrchestratorError, "子项已变化"):
            self.engine.apply_execution_command(PROJECT, "submit", old_submit)
        with self.assertRaisesRegex(OrchestratorError, "计划版本已变化"):
            self.engine.apply_execution_command(PROJECT, "replan", obsolete)
        for reverse in [self.replan_body(NAR, SYS), self.replan_body(SECOND, FIRST, kind="group")]:
            with self.assertRaises(OrchestratorError):
                self.engine.apply_execution_command(PROJECT, "replan", reverse)
        self.assertEqual(self.engine.get_execution(PROJECT)["last_event_seq"], revised["last_event_seq"])
        self.submit(SYS)
        self.claim(NAR)
        self.assertGreater(self.item(NAR)["generation"], item["generation"])

    def test_runtime_replan_reuses_unchanged_approval_and_invalidates_candidate_and_approval(self):
        self.start_demo()
        self.deliver()
        prior_approval = self.body(**self.decision_values(NAR))
        prior_gate = self.body(**self.group_values())
        sys_artifact = self.item(SYS)["artifact"]
        updated = self.engine.apply_execution_command(PROJECT, "replan", self.replan_body(SYS, NAR))
        self.assertIn(SYS, updated["plan"]["last_revision"]["reused_ids"])
        self.assertEqual(self.item(SYS)["artifact"], sys_artifact)
        self.assertIsNone(self.group()["candidate"])
        self.assertIsNone(self.group()["delivery"])
        for action, body in [("revoke", prior_approval), ("receive", prior_gate)]:
            with self.assertRaises(OrchestratorError):
                self.engine.apply_execution_command(PROJECT, action, body)
        added = self.engine.get_execution(PROJECT)["plan"]
        self.engine.apply_execution_command(PROJECT, "replan", self.replan_body(SYS, NAR, operation="remove"))
        self.assertEqual(self.engine.get_execution(PROJECT)["plan"]["revision_seq"], added["revision_seq"] + 1)
        self.assertEqual(self.item(NAR)["depends_on"], [])
        self.produce(NAR)
        self.command("approve", **self.decision_values(NAR))
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        self.command("deliver", **self.group_values())
        self.command("receive", **self.group_values())
        self.command("activate", **self.group_values())
        with self.assertRaisesRegex(OrchestratorError, "已生效"):
            self.engine.apply_execution_command(PROJECT, "replan", self.replan_body(SYS, NAR))
        self.assertEqual(self.plan_entry(SECOND)["status"], "READY")

    def test_runtime_group_dependency_holds_until_new_upstream_engineering_receipt(self):
        self.start()
        self.command("dispatch", group_id=SECOND)
        self.group_id = SECOND
        self.claim("SYS-002")
        revised = self.engine.apply_execution_command(PROJECT, "replan", self.replan_body(FIRST, SECOND, kind="group"))
        self.assertEqual(revised["plan"]["last_revision"]["revoked_claim_ids"], ["SYS-002"])
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.assertFalse(self.group()["mutable"])
        self.engine.apply_execution_command(PROJECT, "replan", self.replan_body(FIRST, SECOND, kind="group", operation="remove"))
        self.assertTrue(self.group()["mutable"])
        self.engine.apply_execution_command(PROJECT, "replan", self.replan_body(FIRST, SECOND, kind="group"))
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.group_id = FIRST
        self.deliver()
        self.command("receive", **self.group_values())
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.command("activate", **self.group_values())
        upstream = self.group()["delivery"]["candidate_commit"]
        self.group_id = SECOND
        self.engine = self.new_engine()
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [])
        self.claim("SYS-002")
        self.assertEqual(self.group()["upstream"][FIRST]["candidate_commit"], upstream)

    def test_formal_delta_does_not_release_new_spec_with_historical_receipt(self):
        self.start_demo()
        self.deliver()
        self.command("receive", **self.group_values())
        old = self.body(**self.group_values())
        self.engine.apply_execution_command(PROJECT, "activate", old)
        receipt = self.group()["delivery"]
        _, mode = self.engine.load_project(FIXTURE.parent / "v1.1.0")
        self.assertEqual(mode, "UPGRADE")
        current = self.engine.get_execution(PROJECT)
        self.assertEqual(current["spec_version"], "v1.1.0")
        self.assertEqual(current["plan"]["revision_seq"], 2)
        self.assertEqual(current["historical_deliveries"][0]["candidate_commit"], receipt["candidate_commit"])
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.assertNotEqual(self.engine.get_session(PROJECT).tasks[SYS].state, TaskStatus.SUCCEEDED)
        with self.assertRaisesRegex(OrchestratorError, "规格版本"):
            self.engine.apply_execution_command(PROJECT, "activate", old)
        current = self.engine.apply_execution_command(PROJECT, "dispatch", self.body(spec_version="v1.1.0", group_id=FIRST))
        self.assertEqual(current["groups"][FIRST]["manifest"]["revision_seq"], 2)
        self.assertEqual(set(current["plan"]["last_revision"]["reused_ids"]), {SYS, NAR, LAND})
        self.assertTrue(all(item["state"] == "APPROVED" for item in current["group"]["items"].values()))
        self.assertIsNone(current["groups"][FIRST]["delivery"])
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        for action in ("candidate", "deliver", "receive"):
            current = self.engine.apply_execution_command(PROJECT, action, self.body(spec_version="v1.1.0", **self.group_values()))
        technical = current["group"]["delivery"]
        self.assertEqual(technical["status"], "TECH_ACCEPTED", technical.get("failure"))
        self.assertEqual(self.git_head(), receipt["candidate_commit"])
        current = self.engine.apply_execution_command(PROJECT, "activate", self.body(spec_version="v1.1.0", **self.group_values()))
        self.assertEqual(current["group"]["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertNotEqual(current["group"]["delivery"]["candidate_commit"], receipt["candidate_commit"])
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [])

    def test_execution_delta_rejects_dirty_project_without_changing_spec(self):
        self.start_demo()
        root = self.engine.workspace_mgr.main_workspace(PROJECT)
        untracked = root / "local-notes.txt"
        untracked.write_text("my working file", encoding="utf-8")
        before = self.engine.get_execution(PROJECT)
        with self.assertRaisesRegex(OrchestratorError, "存在本地改动"):
            self.engine.load_project(FIXTURE.parent / "v1.1.0")
        self.assertEqual(self.engine.get_session(PROJECT).spec_version, SPEC)
        self.assertEqual(self.engine.get_execution(PROJECT)["plan"], before["plan"])
        self.assertEqual(untracked.read_text(encoding="utf-8"), "my working file")

    def test_review_p1_delta_preflight_rejects_missing_and_invalid_target_before_writes(self):
        self.delta_templates()
        self.start()
        self.claim(SYS)
        for edit, error in ((None, "没有明确授权"),
                            (lambda groups: groups[0]["items"].append({"task_id": "SYS-999", "rigidity": "AUTO"}),
                             "未知或不受支持")):
            with self.subTest(error=error):
                self.delta_templates(edit)
                before = self.engine.store.load_session(PROJECT)
                events = self.engine.execution.read_events(before, 0)
                head = self.git_head()
                with patch.object(self.engine, "stop_auto_run") as drain, patch.object(self.engine.execution, "reconcile") as sync:
                    with self.assertRaisesRegex(OrchestratorError, error):
                        self.engine.load_project(FIXTURE.parent / "v1.1.0")
                    drain.assert_not_called()
                    sync.assert_not_called()
                self.assertEqual(self.engine.store.load_session(PROJECT), before)
                self.assertEqual(self.engine.execution.read_events(before, 0), events)
                self.assertEqual(self.git_head(), head)
                self.assertFalse((self.engine.store.project_dir(PROJECT) / "handoffs/v1.1.0").exists())
        self.submit(SYS)
        self.assertEqual(self.item(SYS)["state"], "APPROVED")

    def test_review_p1_delta_preflight_allows_removing_source_from_target_template(self):
        self.delta_templates(lambda groups: groups[0]["items"].pop())
        self.start()
        self.deliver()
        previous = self.receive_and_activate()
        session, mode = self.engine.load_project(FIXTURE.parent / "v1.1.0")
        self.assertEqual(mode, "UPGRADE")
        self.assertEqual(session.tasks[NAR].last_commit, previous)
        self.assertEqual(session.tasks[NAR].state, TaskStatus.SUCCEEDED)
        self.assertNotEqual(session.tasks[SYS].state, TaskStatus.SUCCEEDED)
        snapshot = self.command("dispatch", group_id=FIRST)
        self.assertEqual(set(snapshot["group"]["items"]), {SYS})
        self.assertEqual(snapshot["plan"]["groups"][1]["blockers"], [FIRST])

    def test_review_p1_delta_renamed_group_uses_verified_historical_ownership(self):
        renamed = "TG-GDD-M02-RENAMED"
        self.delta_templates(lambda groups: groups[1].update(group_id=renamed, checkpoint=f"{renamed}-M1"))
        self.start()
        self.deliver()
        self.receive_and_activate()
        self.deliver_second()
        root = self.engine.workspace_mgr.main_workspace(PROJECT)
        git = self.engine.workspace_mgr.git_for(PROJECT)
        rel = "game/src/systems/sys-002/sys-002_system.json"
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        source = next(file for file in self.item("SYS-002")["artifact"]["files"] if file["path"] == rel)
        path.write_bytes(source["preview"].encode("utf-8"))
        self.assertEqual(compute_file_sha256(path), source["sha256"])
        self.assertTrue(git.commit_all("preserve unchanged file in baseline")[1])
        old = self.receive_and_activate()
        ok, old_diff = git._run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", old])
        self.assertTrue(ok)
        self.assertNotIn(rel, old_diff.splitlines())
        self.group_id = None
        self.engine.load_project(FIXTURE.parent / "v1.1.0")
        self.command("dispatch", group_id=FIRST)
        self.command("candidate", **self.group_values())
        self.command("deliver", **self.group_values())
        self.receive_and_activate()
        self.deliver_second(renamed)
        before = path.read_bytes()
        path.write_text('{"manual_change": true}', encoding="utf-8")
        self.assertTrue(git.commit_all("local manual change")[1])
        protected = self.git_head()
        self.command("receive", **self.group_values())
        self.assertEqual(self.group()["delivery"]["failure"]["code"], "FILE_CONFLICT")
        self.assertEqual(self.git_head(), protected)
        path.unlink()
        self.assertTrue(git.commit_all("local manual deletion")[1])
        self.command("receive", **self.group_values())
        self.assertEqual(self.group()["delivery"]["failure"]["code"], "FILE_CONFLICT")
        self.assertFalse(path.exists())
        path.write_bytes(before)
        self.assertTrue(git.commit_all("restore verified project contents")[1])
        new = self.receive_and_activate()
        self.assertNotEqual(new, old)
        self.assertNotEqual(path.read_bytes(), before)
        self.assertTrue(git._run_git(["merge-base", "--is-ancestor", old, new])[0])

    def test_review_p1_e8_rejects_git_missing_package_and_generated_files(self):
        self.start_demo()
        self.deliver()
        root = self.engine.workspace_mgr.main_workspace(PROJECT)
        git = self.engine.workspace_mgr.git_for(PROJECT)
        ignore = root / ".gitignore"
        for path in ("game/tests/systems/sys-001/sys-001_unit.json", "game/src/generated/narrative_index.json"):
            with self.subTest(path=path):
                generated = root / path
                if generated.is_file():
                    generated.unlink()
                ignore.write_text(f"/{path}\n", encoding="utf-8")
                self.assertTrue(git.commit_all("ignore required output")[1])
                base = self.git_head()
                self.command("receive", **self.group_values())
                receipt = self.group()["delivery"]
                self.assertEqual(receipt["status"], "TECH_REJECTED")
                self.assertEqual(receipt["failure"]["code"], "CANDIDATE_FILE_DIGEST")
                self.assertEqual(receipt["failure"]["evidence"]["path"], path)
                self.assertIsNone(receipt["failure"]["evidence"]["actual"])
                with self.assertRaises(OrchestratorError):
                    self.command("activate", **self.group_values())
                self.assertEqual(self.git_head(), base)
                self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")
        ignore.unlink()
        self.assertTrue(git.commit_all("restore Git staging for outputs")[1])
        base = self.git_head()
        changed = "game/tests/systems/sys-001/sys-001_unit.json"

        def change_staged_file(git, args, *, cwd=None):
            if args[0] == "commit":
                (cwd / changed).write_bytes(b'{"different": true}\n')
                integration_git(git, ["add", "--", changed], cwd=cwd)
            return integration_git(git, args, cwd=cwd)

        with patch("orchestrator.execution_integration._git", side_effect=change_staged_file):
            self.command("receive", **self.group_values())
        failure = self.group()["delivery"]["failure"]
        self.assertEqual(failure["code"], "CANDIDATE_FILE_DIGEST")
        self.assertEqual(failure["evidence"]["path"], changed)
        self.assertIsNotNone(failure["evidence"]["actual"])
        self.assertEqual(self.git_head(), base)
        self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")
        self.receive_and_activate()
        self.assertEqual(self.plan_entry(SECOND)["status"], "READY")

    def test_review_p1_g4_revokes_receipts_through_restart_and_requires_new_delivery(self):
        self.start_demo()
        self.deliver()
        self.command("receive", **self.group_values())
        old_activation = self.body(**self.group_values())
        activated = self.engine.apply_execution_command(PROJECT, "activate", old_activation)
        self.assertEqual(activated["group"]["delivery"]["status"], "MILESTONE_ACTIVE")
        old_first = activated["group"]["delivery"]["candidate_commit"]
        self.deliver_second()
        old_second = self.receive_and_activate()
        self.advance_to_release()
        baseline = self.git_head()
        self.group_id = None
        with patch.object(self.engine, "_apply_release_rework", side_effect=RuntimeError("interrupted after receipt revocation")):
            with self.assertRaises(RuntimeError):
                self.engine.apply_gate_decision(PROJECT, "G4", "reject_tasks", payload={"task_ids": [SYS]})
        self.assertEqual(self.engine.store.load_session(PROJECT).tasks[SYS].state, TaskStatus.SUCCEEDED)
        self.engine = self.new_engine()
        session = self.engine.get_session(PROJECT)
        self.assertEqual(session.project_state, ProjectState.RUNNING)
        self.assertIsNone(session.tasks[SYS].last_commit)
        self.assertEqual(session.tasks[SYS].state, TaskStatus.PENDING)
        self.assertEqual(session.tasks["SYS-002"].state, TaskStatus.PENDING)
        self.assertEqual(self.git_head(), baseline)
        snapshot = self.engine.get_execution(PROJECT)
        self.assertEqual({row["candidate_commit"] for row in snapshot["historical_deliveries"]}, {old_first, old_second})
        self.assertTrue(all(row["revoked_at"] for row in snapshot["historical_deliveries"]))
        self.assertIsNone(snapshot["groups"][FIRST]["delivery"])
        self.assertIsNone(snapshot["groups"][SECOND]["delivery"])
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.assertEqual(self.item(SYS)["state"], "QUEUED")
        self.assertEqual(self.item(NAR)["state"], "APPROVED")
        self.assertEqual(self.item(LAND)["state"], "QUEUED")
        replay = self.engine.apply_execution_command(PROJECT, "activate", old_activation)
        self.assertTrue(replay["replayed"])
        self.assertIsNone(replay["groups"][FIRST]["delivery"])
        with self.assertRaises(OrchestratorError):
            self.engine.apply_execution_command(PROJECT, "activate", {**old_activation, "command_id": str(uuid4())})
        self.assertEqual(self.engine.run_wave(PROJECT), [])
        self.assertNotEqual(self.engine.get_session(PROJECT).tasks[SYS].state, TaskStatus.SUCCEEDED)
        self.produce(SYS)
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        self.command("deliver", **self.group_values())
        self.assertNotEqual(self.receive_and_activate(), old_first)
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [])
        self.group_id = SECOND
        self.deliver("SYS-002", "NAR-002", "SYS-LND-NAR-002")
        self.assertNotEqual(self.receive_and_activate(), old_second)
        self.advance_to_release()

    def test_delivery_prerequisites_rework_and_persisted_receipts(self):
        self.assertEqual(self.engine.get_execution(PROJECT)["dispatch_blocker"], "project_gate")
        with self.assertRaises(OrchestratorError):
            self.command("dispatch")
        launched = self.start()["group"]
        self.assertEqual({task["task_id"] for task in launched["manifest"]["tasks"]}, {SYS, NAR, LAND})
        self.assertEqual(sum(row["total"] for row in launched["progress"]), 3)
        self.assertEqual(len(launched["blockers"]), 3)
        with self.assertRaises(OrchestratorError):
            self.claim(LAND)
        self.produce(SYS)
        self.produce(NAR)
        self.assertEqual(self.item(SYS)["state"], "APPROVED")
        self.assertEqual(self.item(NAR)["state"], "PENDING_GOD")
        rejected = self.decision_values(NAR)
        self.command("reject", **rejected, reason="重提当前叙事产物")
        self.produce(NAR)
        with self.assertRaises(OrchestratorError):
            self.command("approve", **{**rejected, "expected_revision": self.item(NAR)["state_revision"]})
        self.command("approve", **self.decision_values(NAR))
        with self.assertRaises(OrchestratorError):
            self.command("candidate", **self.group_values())
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        with self.assertRaises(OrchestratorError):
            self.command("activate", **self.group_values())
        self.command("deliver", **self.group_values())
        with self.assertRaises(OrchestratorError):
            self.command("revoke", **self.decision_values(NAR))
        with self.assertRaises(OrchestratorError):
            self.command("activate", **self.group_values())
        self.command("receive", **self.group_values())
        checks = self.group()["delivery"]["verification"]
        self.assertIn(("PROJECT.BUILD", "NOT_RUN"), [(check["check_id"], check["result"]) for check in checks])
        body = self.body(**self.group_values())
        active = self.engine.apply_execution_command(PROJECT, "activate", body)
        self.assertEqual(active["group"]["delivery"]["status"], "MILESTONE_ACTIVE")
        self.engine = self.new_engine()
        replay = self.engine.apply_execution_command(PROJECT, "activate", body)
        self.assertTrue(replay["replayed"])
        self.assertEqual(active["last_event_seq"], replay["last_event_seq"])
        self.assertEqual(self.group()["delivery"], active["group"]["delivery"])
        self.assertEqual(self.engine.get_session(PROJECT).tasks["QA-FINAL"].state, TaskStatus.PENDING)
        events = self.engine.execution.read_events(self.engine.get_session(PROJECT), 0)
        self.assertEqual(sum(e["event_type"] == "project_review_result" for e in events), 1)
        self.assertEqual([e["seq"] for e in events], sorted({e["seq"] for e in events}))
        progress = [e["payload"]["snapshot_seq"] for e in events if e["event_type"] == "part_completed"]
        self.assertEqual(progress, list(range(1, len(progress) + 1)))

    def test_candidate_revocation_invalidates_landing_and_stale_delivery(self):
        self.start()
        self.produce(SYS)
        self.produce(NAR)
        self.command("approve", **self.decision_values(NAR))
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        old_candidate = self.group_values()
        self.command("revoke", **self.decision_values(NAR))
        self.assertEqual(self.item(LAND)["state"], "QUEUED")
        self.assertIsNone(self.group()["candidate"])
        self.command("approve", **self.decision_values(NAR))
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        with self.assertRaises(OrchestratorError):
            self.command("deliver", **{**old_candidate, "expected_revision": self.group()["state_revision"]})
        self.assertIsNone(self.group()["delivery"])

    def test_expired_generation_recovery_and_concurrent_cas(self):
        self.start()
        self.claim(NAR)
        old = self.item(NAR)["claim"]
        self.engine = self.new_engine()
        with patch("orchestrator.execution.time.time", return_value=old["expires_at"] + 1):
            self.claim(NAR)
            now = self.item(NAR)
            with self.assertRaises(OrchestratorError):
                self.command("submit", task_id=NAR, expected_revision=now["state_revision"],
                             generation=old["generation"], claim_token=old["token"])
            self.submit(NAR)
        values = self.decision_values(NAR)
        with self.assertRaises(OrchestratorError):
            self.command("approve", **{**values, "sha256": "incorrect"})
        engines = [self.engine, self.new_engine()]

        def approve(engine):
            try:
                engine.apply_execution_command(PROJECT, "approve", self.body(**values))
                return "approved"
            except OrchestratorError as exc:
                return exc.code

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(approve, engines)), ["approved", "ERR_EXEC_CONFLICT"])
        self.assertEqual(self.item(NAR)["state"], "APPROVED")

    def test_write_scope_uses_segments(self):
        self.assertTrue(is_path_allowed("game/art/asset.png", ["game/art"]))
        self.assertFalse(is_path_allowed("game/artifacts/asset.png", ["game/art"]))
        self.assertFalse(is_path_allowed("game/art/../asset.png", ["game/art"]))

    def test_project_reset_cannot_apply_old_group_approval_to_identical_artifact(self):
        self.start()
        self.produce(NAR)
        stale = self.body(**self.decision_values(NAR))
        self.engine.load_project(FIXTURE, force_new_project=True)
        self.start()
        self.produce(NAR)
        self.assertEqual(stale["sha256"], self.item(NAR)["artifact"]["sha256"])
        with self.assertRaisesRegex(OrchestratorError, "执行组授权已变化"):
            self.engine.apply_execution_command(PROJECT, "approve", stale)
        self.assertEqual(self.item(NAR)["state"], "PENDING_GOD")

    def test_two_groups_dispatch_after_git_promotion_and_human_gate(self):
        self.start_demo()
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.assertEqual(self.plan_entry(SECOND)["business_milestones"], ["vertical_slice_act1"])
        self.assertNotEqual(self.plan_entry(SECOND)["checkpoint"], self.plan_entry(FIRST)["checkpoint"])
        with self.assertRaisesRegex(OrchestratorError, "仍等待前置生效"):
            self.command("dispatch", group_id=SECOND)
        wave = self.engine.run_wave(PROJECT)
        self.assertTrue(wave)
        self.assertTrue(set(wave).isdisjoint({SYS, NAR, "SYS-002", "NAR-002"}))
        self.deliver()
        base = self.git_head()
        self.command("receive", **self.group_values())
        receipt = self.group()["delivery"]
        self.assertEqual(receipt["status"], "TECH_ACCEPTED")
        self.assertEqual(receipt["integration_base"], base)
        self.assertEqual(self.git_head(), base)
        workspace = self.engine.workspace_mgr.main_workspace(PROJECT)
        path = "game/data/landings/nar-001/index.json"
        self.assertFalse((workspace / path).exists())
        ok, content = self.engine.workspace_mgr.git_for(PROJECT)._run_git(["show", f'{receipt["candidate_commit"]}:{path}'])
        self.assertTrue(ok)
        self.assertIn("source_sha256", content)
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.assertNotEqual(self.engine.get_session(PROJECT).tasks[SYS].state, TaskStatus.SUCCEEDED)
        self.command("activate", **self.group_values())
        self.assertEqual(self.git_head(), receipt["candidate_commit"])
        self.assertTrue((workspace / path).is_file())
        self.engine = self.new_engine()
        self.assertEqual(self.plan_entry(SECOND)["status"], "READY")
        dispatched = self.command("dispatch", group_id=SECOND)
        self.group_id = SECOND
        self.assertEqual(dispatched["groups"][SECOND]["upstream"][FIRST]["candidate_commit"], receipt["candidate_commit"])
        with self.assertRaises(OrchestratorError):
            self.command("dispatch", group_id=SECOND)
        self.deliver("SYS-002", "NAR-002", "SYS-LND-NAR-002")
        self.command("receive", **self.group_values())
        self.assertEqual(self.group()["delivery"]["integration_base"], receipt["candidate_commit"])
        self.command("activate", **self.group_values())
        self.assertTrue((workspace / "game/data/landings/nar-002/index.json").is_file())
        session = self.engine.get_session(PROJECT)
        self.assertEqual(session.tasks["SYS-002"].state, TaskStatus.SUCCEEDED)
        self.assertEqual(session.tasks["QA-FINAL"].state, TaskStatus.PENDING)
        self.assertNotIn([SYS, "SYS-002"], session.edges)

    def test_receive_conflict_and_stale_baseline_leave_main_and_dependencies_intact(self):
        self.start_demo()
        self.deliver()
        workspace = self.engine.workspace_mgr.main_workspace(PROJECT)
        path = "game/data/landings/nar-001/index.json"
        existing = workspace / path
        existing.parent.mkdir(parents=True)
        existing.write_text("user-owned artifact", encoding="utf-8")
        git = self.engine.workspace_mgr.git_for(PROJECT)
        self.assertTrue(git.commit_all("existing project file")[1])
        protected = self.git_head()
        self.command("receive", **self.group_values())
        self.assertEqual(self.group()["delivery"]["failure"]["code"], "FILE_CONFLICT")
        self.assertEqual(existing.read_text(encoding="utf-8"), "user-owned artifact")
        self.assertEqual(self.git_head(), protected)
        with self.assertRaises(OrchestratorError):
            self.command("activate", **self.group_values())
        self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")

        existing.unlink()
        self.assertTrue(git.commit_all("remove conflicting test file")[1])
        self.command("receive", **self.group_values())
        stale = self.group_values()
        unrelated = workspace / "project-notes.txt"
        unrelated.write_text("new baseline", encoding="utf-8")
        self.assertTrue(git.commit_all("advance integration baseline")[1])
        protected = self.git_head()
        self.command("activate", **stale)
        self.assertEqual(self.group()["delivery"]["failure"]["code"], "BASE_CHANGED")
        self.assertEqual(self.git_head(), protected)
        self.assertFalse(existing.exists())
        self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")
        self.command("receive", **self.group_values())
        self.assertEqual(self.group()["delivery"]["integration_base"], protected)
        with self.assertRaises(OrchestratorError):
            self.command("activate", **{**stale, "expected_revision": self.group()["state_revision"]})
        self.command("activate", **self.group_values())
        self.assertTrue(existing.is_file())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "new baseline")

    def test_signed_promotion_recovers_after_git_update_without_duplicate_events(self):
        self.start_demo()
        self.deliver()
        self.command("receive", **self.group_values())
        body = self.body(**self.group_values())
        commit = self.group()["delivery"]["candidate_commit"]

        def crash_after_git(manager, session, receipt):
            publish_package(manager, session, receipt)
            raise RuntimeError("interrupted before recording activation")

        with patch("orchestrator.execution.publish_package", side_effect=crash_after_git):
            with self.assertRaises(RuntimeError):
                self.engine.apply_execution_command(PROJECT, "activate", body)
        self.assertEqual(self.git_head(), commit)
        before_projection = self.engine.store.load_session(PROJECT)
        self.assertNotEqual(before_projection.tasks[SYS].state, TaskStatus.SUCCEEDED)
        self.engine = self.new_engine()
        with self.http_client() as request:
            for _ in range(2):
                status, data = request("/session")
                self.assertEqual(status, 200)
                self.assertEqual(data["session"]["tasks"][SYS]["state"], TaskStatus.SUCCEEDED.value)
                self.assertEqual(data["session"]["tasks"][SYS]["last_commit"], commit)
                self.assertEqual(sum(entry["commit_hash"] == commit for entry in data["session"]["git_commits"]), 1)
            status, graph = request("/graph")
            self.assertEqual(status, 200)
            self.assertEqual(next(task for task in graph["tasks"] if task["task_id"] == SYS)["state"], TaskStatus.SUCCEEDED.value)
        self.assertEqual(self.group()["delivery"]["status"], "MILESTONE_ACTIVE")
        # Also exercise SQLite already active but the session projection lost before its save.
        self.engine.store.save_session(before_projection)
        self.engine = self.new_engine()
        recovered = self.engine.get_session(PROJECT)
        self.assertEqual(recovered.tasks[SYS].last_commit, commit)
        self.assertEqual(recovered.tasks[SYS].state, TaskStatus.SUCCEEDED)
        self.assertEqual(self.engine.get_session(PROJECT), recovered)
        self.assertEqual(sum(entry.commit_hash == commit for entry in recovered.git_commits), 1)
        self.assertTrue(self.engine.apply_execution_command(PROJECT, "activate", body)["replayed"])
        events = self.engine.execution.read_events(self.engine.get_session(PROJECT), 0)
        self.assertEqual(sum(event["event_type"] == "project_review_result" for event in events), 1)
        self.assertEqual(self.plan_entry(SECOND)["status"], "READY")

    def test_projected_cycle_is_rejected_atomically(self):
        self.start_demo()
        before = self.engine.get_execution(PROJECT)
        clean = self.engine.get_session(PROJECT)
        changed = clean.model_copy(deep=True)
        changed.tasks[NAR].depends_on.append("SYS-002")
        self.engine.store.save_session(changed)
        invalid = self.engine.get_execution(PROJECT)
        self.assertIn("等待环", invalid["plan"]["error"])
        self.assertFalse(invalid["mutable"])
        self.assertEqual(invalid["plan"]["graph_sha256"], before["plan"]["graph_sha256"])
        with self.assertRaisesRegex(OrchestratorError, "等待环"):
            self.claim(SYS)
        self.engine.store.save_session(clean)
        restored = self.engine.get_execution(PROJECT)
        self.assertEqual(before["last_event_seq"], restored["last_event_seq"])
        self.assertEqual(before["group"]["manifest"], restored["group"]["manifest"])

    def test_legacy_local_delivery_is_archived_without_releasing_new_group(self):
        self.engine.get_execution(PROJECT)
        with closing(sqlite3.connect(self.engine.execution.database)) as db, db:
            legacy = {"group_id": FIRST, "delivery": {"status": "MILESTONE_ACTIVE"}}
            db.execute("INSERT INTO execution_groups VALUES (?,?,?)", (PROJECT, SPEC, json.dumps(legacy)))
        self.start_demo()
        state = self.engine.get_execution(PROJECT)
        self.assertEqual(state["legacy"], {"group_id": FIRST, "delivery_status": "MILESTONE_ACTIVE"})
        self.assertEqual(self.plan_entry(SECOND)["blockers"], [FIRST])
        self.assertIsNone(state["groups"][FIRST]["delivery"])

    def test_review_evidence_replay_and_routes(self):
        self.start_demo()
        self.produce(SYS)
        self.produce(NAR)
        self.command("approve", **self.decision_values(NAR))
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        self.command("rejectpackage", **self.group_values(), reason="需要定位")
        pending = self.group()["pending_review"]
        self.assertEqual(self.group()["dispatch_orders"][-1]["action"], "ASK_GOD")
        self.assertLess(pending["confidence"], 0.6)
        with self.assertRaises(OrchestratorError):
            self.command("deliver", **self.group_values())
        self.command("resolve", **self.group_values(), reason="确认是绑定问题",
                     scope="merge_itself", review_id=pending["review_id"])
        self.assertEqual(self.item(NAR)["god_reject_count"], 0)
        self.assertIsNone(self.group()["candidate"])
        self.command("candidate", **self.group_values())
        evidence = next(iter(self.group()["candidate"]["items"][NAR]["files"]))
        body = self.body(**self.group_values(), reason="叙事文本应重提", scope="item",
                         target_task_id=NAR, evidence=evidence)
        first = self.engine.apply_execution_command(PROJECT, "rejectpackage", body)
        replay = self.engine.apply_execution_command(PROJECT, "rejectpackage", body)
        self.assertTrue(replay["replayed"])
        self.assertEqual(first["last_event_seq"], replay["last_event_seq"])
        self.assertEqual(self.item(NAR)["god_reject_count"], 1)
        self.assertEqual(self.item(LAND)["state"], "QUEUED")
        self.assertEqual(self.item(SYS)["state"], "APPROVED")
        self.produce(NAR)
        self.assertEqual(self.item(NAR)["artifact"]["version"], 2)
        self.command("approve", **self.decision_values(NAR))
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        self.command("deliver", **self.group_values())
        self.command("receive", **self.group_values())
        base = self.git_head()
        self.command("rejectmilestone", **self.group_values(), reason="交编排复核",
                     scope="orchestrator_merge", evidence="INTEG.L1.v1")
        self.assertEqual(self.group()["dispatch_orders"][-1]["action"], "NOTICE_ONLY")
        self.assertEqual(self.group()["delivery"]["status"], "TECH_REJECTED")
        self.assertEqual(self.item(NAR)["god_reject_count"], 1)
        self.assertEqual(self.group().get("machine_gap_count", 0), 0)
        self.assertEqual(self.git_head(), base)
        self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")

    def test_round_thresholds_two_freezes_restart_and_independent_disposition(self):
        self.start_demo()
        self.produce(NAR)
        self.command("approve", **self.decision_values(NAR))
        for count in range(7):
            self.produce(SYS)
            self.produce(LAND)
            self.command("candidate", **self.group_values())
            evidence = next(iter(self.group()["candidate"]["items"][SYS]["files"]))
            self.command("rejectpackage", **self.group_values(), reason=f"程序返工 {count + 1}",
                         scope="item", target_task_id=SYS, evidence=evidence)
        for count in range(7):
            if count == 0:
                self.command("revoke", **self.decision_values(NAR))
            else:
                self.produce(NAR)
            self.command("reject", **self.decision_values(NAR), reason=f"叙事返工 {count + 1}")
        sys_block = self.item(SYS)["blocking"]
        nar_block = self.item(NAR)["blocking"]
        self.assertEqual(self.item(SYS)["state"], "WAITING_DISPOSITION")
        with self.assertRaises(OrchestratorError):
            self.claim(SYS)
        self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")
        self.engine = self.new_engine()
        with patch("orchestrator.execution.time.time", return_value=max(sys_block["freeze_due_at"], nar_block["freeze_due_at"]) + 1):
            self.assertEqual(self.plan_entry(SECOND)["status"], "FROZEN")
            self.assertCountEqual(self.plan_entry(SECOND)["freeze_reasons"], [sys_block["block_id"], nar_block["block_id"]])
            self.command("retryround", **self.group_values(), task_id=SYS, block_id=sys_block["block_id"], reason="维持标准")
            self.assertEqual(self.plan_entry(SECOND)["freeze_reasons"], [nar_block["block_id"]])
            self.command("retryround", **self.group_values(), task_id=NAR, block_id=nar_block["block_id"], reason="维持标准")
        self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")
        self.assertEqual(self.item(SYS)["god_reject_count"], 7)
        self.assertEqual(self.item(SYS)["reject_round"], 2)
        self.assertEqual(self.item(NAR)["machine_gap_count"], 0)
        session = self.engine.get_session(PROJECT)
        events = []
        while page := self.engine.execution.read_events(session, events[-1]["seq"] if events else 0):
            events.extend(page)
        warnings = [e["payload"]["level"] for e in events if e["event_type"] == "delay_warning" and e["payload"]["task_id"] == SYS]
        self.assertEqual(warnings, [1, 2, 3])

    def test_technical_gaps_and_abandonment_never_approve_a_package(self):
        self.start_demo()
        from orchestrator.execution import ExecutionService

        produce = ExecutionService._produce

        def failed_screen(*args):
            artifact = produce(*args)
            artifact["checks"][0]["result"] = "FAIL"
            return artifact

        with patch.object(ExecutionService, "_produce", side_effect=failed_screen):
            self.produce(NAR)
        self.assertEqual(self.item(NAR)["machine_gap_count"], 1)
        self.assertEqual(self.item(NAR)["god_reject_count"], 0)
        for count in range(7):
            self.produce(NAR)
            self.command("reject", **self.decision_values(NAR), reason=f"待重提 {count + 1}")
        block = self.item(NAR)["blocking"]
        before = self.git_head()
        self.command("abandongroup", **self.group_values(), task_id=NAR, block_id=block["block_id"], reason="人工终止")
        self.assertEqual(self.plan_entry(FIRST)["status"], "ABANDONED")
        self.assertEqual(self.plan_entry(SECOND)["status"], "BLOCKED")
        self.assertTrue(all(item["state"] == "ABANDONED" for item in self.group()["items"].values()))
        self.assertEqual(self.item(NAR)["machine_gap_count"], 1)
        self.assertEqual(self.git_head(), before)


if __name__ == "__main__":
    unittest.main()

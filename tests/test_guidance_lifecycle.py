"""Regression tests for guidance_notes lifecycle (round-scoped, consumed, replaceable).

Covers:
1. L2 G2 rework replaces task.guidance_notes instead of appending across rounds.
2. L2 E8 TECH_ACCEPTED / activate consume and clear group guidance (audit kept in payload).
3. L3 REWORK_TASK resets item guidance; redispatch only exposes the current attachment's guidance.
4. L3 _produce receives only current-round guidance (stale session-level notes do not leak).
5. L2 guidance override API (POST /api/projects/{pid}/tasks/{tid}/guidance) sets/clears notes.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from execution_plane import Model, Producer, StandaloneExecutionRuntime
from execution_plane.service import ExecutionService, _feedback_list
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.server import OrchestratorHTTPServer
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import TaskStatus
from se_contracts.state_owner import force_rmtree

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"

BASE_FILES = {
    "game/package.json": json.dumps(
        {
            "name": "xiyou-nverguo",
            "version": "1.0.0",
            "type": "module",
            "scripts": {"build": "node tools/build_check.mjs", "test": "node tools/run_smoke_tests.mjs"},
        },
        indent=2,
        ensure_ascii=False,
    )
    + "\n",
    "game/index.html": (
        "<!doctype html>\n<html><head><link rel=\"stylesheet\" href=\"./styles.css\"></head>\n"
        "<body><canvas id=\"stage\"></canvas>\n"
        "<script type=\"module\" src=\"./src/main.js\"></script></body></html>\n"
    ),
    "game/styles.css": "/* MARKER_CSS */\nbody { margin: 0; background: #101010; color: #eee; }\n",
    "game/src/main.js": (
        "// MARKER_MAIN_JS\n"
        "export function boot() { return 'MARKER_READY'; }\n"
        + ("// filler line for substantive entry size check\n" * 20)
    ),
    "game/tools/build_check.mjs": "// MARKER_BUILD_MJS\nexport const buildOk = true;\n",
    "game/tools/run_smoke_tests.mjs": "// MARKER_SMOKE_MJS\nexport const smokeOk = true;\n",
    "game/tools/scenario_replay.mjs": "// MARKER_REPLAY_MJS\nexport const replayOk = true;\n",
}


def _engine_config(root: Path) -> dict:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
    }


class _RecordingCalls:
    def __init__(self, files=None, review_passed=True):
        self.files = dict(files or BASE_FILES)
        self.review_passed = review_passed
        self.contexts = []
        self.last_model_used = "fake-model"
        self.last_used_fallback = False

    def call(self, spec, instructions, context):
        self.contexts.append((instructions, context))
        if "独立核对" in instructions:
            return {"passed": self.review_passed, "reason": "已读取全部源码正文并核对。"}
        return {"files": [{"path": path, "content": content} for path, content in self.files.items()]}

    def note(self, value):
        return str(value)


def _make_producer() -> Producer:
    return Producer(
        id="tech-producer",
        discipline="tech",
        adapter="api",
        provider="magpie",
        model="fake-producer",
        api_base="http://127.0.0.1:3425/v1",
    )


def _make_reviewer() -> Model:
    return Model(
        adapter="api",
        provider="magpie",
        model="fake-reviewer",
        api_base="http://127.0.0.1:3425/v1",
    )


def _runtime(root: Path, **extra) -> StandaloneExecutionRuntime:
    cfg = {"state_root": str(root / "l3_state")}
    cfg.update(extra)
    return StandaloneExecutionRuntime(cfg, base_dir=ROOT, force_mock=False)


class TestL2GuidanceLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="l2_guidance_lifecycle_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _new_engine(self) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        channel = InMemoryExecutionChannel(blob_root=self._tmp / "blobs")
        engine = OrchestratorEngine(
            _engine_config(self._tmp),
            base_dir=ROOT,
            force_mock=True,
            channel=channel,
        )
        return engine, channel

    @staticmethod
    def _control_events(channel: InMemoryExecutionChannel):
        return [
            record["event"]
            for record in channel.sent_events
            if record["event"]["event_type"] == "execution_control"
        ]

    def _prepared_engine(self) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        engine, channel = self._new_engine()
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return engine, channel

    def test_g2_rework_replaces_guidance_across_rounds(self) -> None:
        engine, channel = self._prepared_engine()
        stored = engine.get_session(PROJECT)
        task = stored.tasks["TECH-001"]
        task.state = TaskStatus.FAILED
        task.guidance_notes = ["陈旧 guidance：AUD/ART/NAR findings", "上上轮 guidance"]
        engine.store.save_session(stored)

        engine.apply_gate_decision(
            PROJECT,
            "G2",
            {
                "task_id": "TECH-001",
                "action": "rework",
                "guidance": "第一轮指导：只修 SYS-001",
                "actor": "human_director",
                "note": "round 1",
            },
        )
        task = engine.get_session(PROJECT).tasks["TECH-001"]
        self.assertEqual(task.guidance_notes, ["第一轮指导：只修 SYS-001"])

        stored = engine.get_session(PROJECT)
        stored.tasks["TECH-001"].state = TaskStatus.FAILED
        engine.store.save_session(stored)
        engine.apply_gate_decision(
            PROJECT,
            "G2",
            {
                "task_id": "TECH-001",
                "action": "rework",
                "guidance": "第二轮指导：只修 game/src/systems/state.js",
                "actor": "human_director",
                "note": "round 2",
            },
        )
        task = engine.get_session(PROJECT).tasks["TECH-001"]
        self.assertEqual(task.guidance_notes, ["第二轮指导：只修 game/src/systems/state.js"])
        self.assertEqual(len(task.guidance_notes), 1)

        controls = self._control_events(channel)
        self.assertEqual(len(controls), 2)
        self.assertEqual(controls[-1]["payload"]["target_task_ids"], ["TECH-001"])
        self.assertEqual(controls[-1]["payload"]["decided_by"], "human_director")
        events = engine.store.read_events(PROJECT)
        g2_events = [ev for ev in events if ev.get("event_type") == "GATE_G2_DECIDED"]
        self.assertEqual(g2_events[-1]["payload"]["replaced_guidance_notes"], {"TECH-001": ["第一轮指导：只修 SYS-001"]})

    def test_g2_rework_with_multiple_tasks_replaces_each(self) -> None:
        engine, _ = self._prepared_engine()
        stored = engine.get_session(PROJECT)
        for tid in ("TECH-001", "SYS-001"):
            stored.tasks[tid].state = TaskStatus.FAILED
            stored.tasks[tid].guidance_notes = [f"{tid} 旧 guidance"]
        engine.store.save_session(stored)

        engine.apply_gate_decision(
            PROJECT,
            "G2",
            {
                "task_ids": ["TECH-001", "SYS-001"],
                "action": "rework",
                "guidance": "本轮统一指导",
                "actor": "human_director",
            },
        )
        session = engine.get_session(PROJECT)
        for tid in ("TECH-001", "SYS-001"):
            self.assertEqual(session.tasks[tid].guidance_notes, ["本轮统一指导"])

    def _delivery_payload(self, auth_id: str) -> tuple[dict, dict]:
        text = "<!doctype html><html><body>ok</body></html>\n"
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        files = {"game/index.html": sha}
        item_sha = stable_json_sha256(files)
        artifacts = {
            "TECH-001": {
                "artifact_id": "TECH-001",
                "version": 1,
                "sha256": item_sha,
                "files": [{"path": "game/index.html", "sha256": sha, "text": text}],
            }
        }
        pkg = {
            "items": {"TECH-001": {"artifact_version": 1, "sha256": item_sha, "files": files}},
            "bindings": [],
            "baseline": "test-baseline",
            "manifest_sha256": stable_json_sha256({"group_id": BOOT, "files": files}),
        }
        delivery = {
            "group_id": BOOT,
            "authorization_id": auth_id,
            "candidate_id": "cand-guidance-lifecycle",
            "package_sha256": stable_json_sha256(pkg),
            **pkg,
            "status": "DELIVERED",
        }
        return delivery, artifacts

    def test_receive_tech_accepted_and_activate_clear_consumed_guidance(self) -> None:
        engine, channel = self._prepared_engine()
        stored = engine.get_session(PROJECT)
        stored.tasks["TECH-001"].guidance_notes = ["待消费 guidance：本轮指导"]
        engine.store.save_session(stored)
        engine.dispatch_ready_groups(PROJECT)
        auth_id = channel.sent_events[-1]["event"]["payload"]["authorization_id"]
        delivery, artifacts = self._delivery_payload(auth_id)

        accepted_receipt = {
            "verdict": "TECH_ACCEPTED",
            "group_id": BOOT,
            "candidate_id": delivery["candidate_id"],
            "package_sha256": delivery["package_sha256"],
            "manifest_sha256": delivery["manifest_sha256"],
            "baseline": delivery["baseline"],
            "candidate_commit": "a" * 40,
            "candidate_tree": "b" * 40,
            "integration_base": delivery["baseline"],
            "tree_files": {},
            "managed_outputs": {},
            "verification": [],
        }
        with patch("orchestrator.engine.receive_e8_package", return_value=accepted_receipt):
            receipt = engine.receive_e8_package(PROJECT, BOOT, delivery_payload=delivery, artifacts=artifacts)
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED")
        self.assertEqual(
            receipt["consumed_guidance_notes"],
            {"TECH-001": ["待消费 guidance：本轮指导"]},
        )
        self.assertEqual(engine.get_session(PROJECT).tasks["TECH-001"].guidance_notes, [])
        events = engine.store.read_events(PROJECT)
        accepted_events = [ev for ev in events if ev.get("event_type") == "E8_TECH_ACCEPTED"]
        self.assertEqual(
            accepted_events[-1]["payload"]["consumed_guidance_notes"],
            {"TECH-001": ["待消费 guidance：本轮指导"]},
        )

        # activate must also clear any guidance that was re-added before milestone activation.
        stored = engine.get_session(PROJECT)
        stored.tasks["TECH-001"].guidance_notes = ["激活时待消费 guidance"]
        engine.store.save_session(stored)
        with patch("orchestrator.engine.publish_e8_package", return_value="c" * 40):
            milestone = engine.activate_milestone(PROJECT, BOOT)
        self.assertEqual(
            milestone["consumed_guidance_notes"],
            {"TECH-001": ["激活时待消费 guidance"]},
        )
        self.assertEqual(engine.get_session(PROJECT).tasks["TECH-001"].guidance_notes, [])


class TestL3GuidanceLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_guidance_lifecycle_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _send(self, rt, session, bundle, event_type, payload, attachment, seq):
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": "exec-v2",
            "source": "orchestrator",
            "project_id": PROJECT,
            "spec_version": SPEC,
            "emitted_at": "2026-12-17T00:00:00Z",
            "emitted_by": "orchestrator",
            "payload": payload,
        }
        key = (session.project_id, session.spec_version)
        digest = stable_json_sha256({"seq": seq, "event": event, "attachment": attachment})
        with closing(rt.service._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rt.service._receive_remote(db, key, session, bundle, seq, event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise
        return event

    def _setup_runtime(self, tmp_name: str = "boot"):
        rt = _runtime(self.root / tmp_name, execution_http_bridge=True)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        bundle = rt._bundles[PROJECT]
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            draft = rt.service._draft(session, bundle)
            plan = {**draft, "dispatched": {}}
            rt.service._save(db, key, plan)
        return rt, session, bundle, plan["revision_seq"]

    @staticmethod
    def _attachment(guidance):
        return {
            "handoff_dir": str(FIXTURE),
            "engine_plugin_id": "html5-web",
            "engine_selection_source": "test",
            "baseline": "test-baseline",
            "head_commit": "0" * 40,
            "tech_commit": None,
            "external_tasks": {},
            "write_scopes": {"TECH-001": ["game/"]},
            "task_contexts": {"TECH-001": {"task_id": "TECH-001", "guidance_notes": list(guidance)}},
        }

    def test_rework_resets_item_guidance_and_redispatch_keeps_only_current_round(self) -> None:
        rt, session, bundle, revision_seq = self._setup_runtime()
        old_guidance = ["旧轮 guidance：AUD/ART/NAR findings 全塞给 SYS-001", "另一条陈旧 tools/replay guidance"]
        self._send(
            rt,
            session,
            bundle,
            "group_dispatched",
            {
                "group_id": BOOT,
                "group_kind": "bootstrap",
                "authorization_id": str(uuid4()),
                "revision_seq": revision_seq,
            },
            self._attachment(old_guidance),
            1,
        )
        item = rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]
        self.assertEqual(item["guidance_notes"], old_guidance)

        self._send(
            rt,
            session,
            bundle,
            "execution_control",
            {
                "action": "REWORK_TASK",
                "reason": "本轮返工原因：只修 SYS-001",
                "target_task_ids": ["TECH-001"],
            },
            {},
            2,
        )
        reworked = rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]
        self.assertEqual(reworked["state"], "REJECTED_BY_GOD")
        self.assertEqual(reworked["guidance_notes"], [])
        self.assertEqual(reworked["feedback"], ["本轮返工原因：只修 SYS-001"])

        current_guidance = "本轮 guidance：只修 game/src/systems/state.js"
        self._send(
            rt,
            session,
            bundle,
            "group_dispatched",
            {
                "group_id": BOOT,
                "group_kind": "bootstrap",
                "authorization_id": str(uuid4()),
                "revision_seq": revision_seq,
            },
            self._attachment([current_guidance]),
            3,
        )
        fresh = rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]
        self.assertEqual(fresh["state"], "QUEUED")
        self.assertEqual(fresh["guidance_notes"], [current_guidance])
        for stale in old_guidance:
            self.assertNotIn(stale, fresh["guidance_notes"])
        self.assertIn("本轮返工原因：只修 SYS-001", fresh["feedback"])
        self.assertIn(current_guidance, fresh["feedback"])

    def test_apply_rework_carryover_drops_old_guidance_but_keeps_feedback(self) -> None:
        old_group = {
            "manifest": {"authorization_id": "auth-old"},
            "items": {
                "TECH-001": {
                    "task_id": "TECH-001",
                    "source_task_id": "TECH-001",
                    "state": "REJECTED_BY_GOD",
                    "guidance_notes": ["旧 guidance"],
                    "feedback": ["旧反馈"],
                    "versions": [],
                }
            },
        }
        new_group = {
            "manifest": {"authorization_id": "auth-new"},
            "items": {
                "TECH-001": {
                    "task_id": "TECH-001",
                    "source_task_id": "TECH-001",
                    "state": "QUEUED",
                    "guidance_notes": [],
                    "feedback": [],
                    "versions": [],
                }
            },
        }
        ExecutionService._apply_rework_carryover(new_group, old_group)
        item = new_group["items"]["TECH-001"]
        self.assertEqual(item["guidance_notes"], [])
        self.assertIn("旧反馈", item["feedback"])

        ExecutionService._merge_guidance_notes(
            new_group,
            {"task_contexts": {"TECH-001": {"task_id": "TECH-001", "guidance_notes": ["本轮新 guidance"]}}},
        )
        self.assertEqual(item["guidance_notes"], ["本轮新 guidance"])
        self.assertNotIn("旧 guidance", item["guidance_notes"])
        self.assertIn("本轮新 guidance", item["feedback"])

    def test_produce_context_has_only_current_round_guidance(self) -> None:
        rt, session, bundle, _revision_seq = self._setup_runtime("produce")
        # Simulate stale session-level guidance: item guidance must remain authoritative.
        session.tasks["TECH-001"].guidance_notes = ["陈旧 session guidance：不得进入 producer"]
        task = session.tasks["TECH-001"]
        item = {
            "task_id": "TECH-001",
            "source_task_id": "TECH-001",
            "req_id": None,
            "title": task.title,
            "discipline": "tech",
            "rigidity": "AUTO",
            "versions": [],
            "feedback": ["本轮返工反馈"],
            "guidance_notes": ["本轮 guidance：只修当前任务"],
            "write_scope": ["game/"],
            "depends_on": [],
            "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "交付可运行 HTML5 工程骨架"}],
            "god_reject_count": 0,
            "machine_gap_count": 0,
            "autorun_retry_count": 0,
        }
        calls = _RecordingCalls()
        rt.service._produce(
            session,
            bundle,
            {"items": {}},
            item,
            {"per_attempt_call_cap": 20},
            agent=_make_producer(),
            reviewer=_make_reviewer(),
            calls=calls,
            review_lock=threading.Lock(),
        )
        producer_ctx = calls.contexts[0][1]
        self.assertEqual(producer_ctx["guidance_notes"], ["本轮 guidance：只修当前任务"])
        self.assertNotIn("陈旧 session guidance：不得进入 producer", producer_ctx["guidance_notes"])
        self.assertIn("本轮返工反馈", producer_ctx["previous_feedback"])


class TestGuidanceOverrideApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="guidance_api_"))
        self.engine = OrchestratorEngine(
            _engine_config(self._tmp),
            base_dir=ROOT,
            force_mock=True,
            channel=InMemoryExecutionChannel(blob_root=self._tmp / "blobs"),
        )
        self.engine.load_project(FIXTURE)
        self.engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    @staticmethod
    def _request(base: str, path: str, body: dict | None = None, headers: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"} if data is not None else {}
        hdrs.update(headers or {})
        req = urllib.request.Request(base + path, data=data, headers=hdrs, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_set_replace_and_clear_guidance_via_http(self) -> None:
        with OrchestratorHTTPServer(("127.0.0.1", 0), self.engine, ROOT / "frontend") as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                path = f"/api/projects/{PROJECT}/tasks/TECH-001/guidance"
                code, res = self._request(base, path, {"guidance_notes": ["指导 A", "指导 B"]})
                self.assertEqual(code, 200, res)
                self.assertEqual(res["guidance_notes"], ["指导 A", "指导 B"])
                code, detail = self._request(base, f"/api/projects/{PROJECT}/tasks/TECH-001")
                self.assertEqual(code, 200)
                self.assertEqual(detail["task"]["guidance_notes"], ["指导 A", "指导 B"])

                code, res = self._request(base, path, {"guidance_notes": ["只保留最新指导"]})
                self.assertEqual(code, 200, res)
                self.assertEqual(res["guidance_notes"], ["只保留最新指导"])
                self.assertEqual(
                    self.engine.get_session(PROJECT).tasks["TECH-001"].guidance_notes,
                    ["只保留最新指导"],
                )

                code, res = self._request(base, path, {"guidance_notes": []})
                self.assertEqual(code, 200, res)
                self.assertEqual(res["guidance_notes"], [])
                self.assertEqual(self.engine.get_session(PROJECT).tasks["TECH-001"].guidance_notes, [])

                code, err = self._request(base, path, {"guidance_notes": "not-a-list"})
                self.assertEqual(code, 400, err)
                self.assertEqual(err["error_code"], "ERR_SCHEMA_INVALID")
                code, err = self._request(base, path, {})
                self.assertEqual(code, 400, err)
                self.assertEqual(err["error_code"], "ERR_SCHEMA_INVALID")
                code, err = self._request(base, path, {"guidance_notes": ["x"]}, headers={"Origin": "http://evil.example"})
                self.assertEqual(code, 403, err)
            finally:
                srv.shutdown()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for L3 review text visibility, rework feedback and re-dispatch.

Covers the real-e2e L3 review/rework loop defects:
1. artifact_file/review_input expose web source text (html/css/js/mjs) to AI.REVIEW.v1.
2. REWORK_TASK string feedback is normalized to list[str] (not split into characters).
3. autorun caps automatic retries for repeated SCREEN_REJECTED failures.
4. L3 accepts a fresh E1 group_dispatched after G2/TECH rework while rejecting active groups.
"""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from execution_plane import Calls, MockWorker, Model, Producer, StandaloneExecutionRuntime
from execution_plane.artifacts import artifact_bytes, artifact_file, artifact_text_excerpt
from execution_plane.service import ExecutionService, _feedback_list
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
FIRST_PILOT = "TG-GDD-M01-PILOT"
XIYOU_TPL = ROOT / "examples" / "execution" / "xiyou.yaml"


WEB_FILES = {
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


class _FakeCalls:
    """Minimal Calls double that records review_input and returns canned producer output."""

    def __init__(self, files=None, review_passed=True, *, verify_excerpts=True):
        self.files = dict(files or WEB_FILES)
        self.review_passed = review_passed
        self.verify_excerpts = verify_excerpts
        self.contexts = []
        self.last_model_used = "fake-model"
        self.last_used_fallback = False

    def call(self, spec, instructions, context):
        self.contexts.append((instructions, context))
        if "独立核对" in instructions:
            review_files = context.get("files") or []
            text_files = [f for f in review_files if f["path"].endswith((".html", ".css", ".js", ".mjs"))]
            excerpts_ok = bool(text_files) and all(bool(f.get("text_excerpt")) for f in text_files)
            passed = self.review_passed and (excerpts_ok or not self.verify_excerpts)
            return {"passed": passed, "reason": "已读取全部源码正文并核对。" if passed else "text_excerpt 为空。"}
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


def _tech_item(session, feedback=None):
    task = session.tasks["TECH-001"]
    return {
        "task_id": "TECH-001",
        "source_task_id": "TECH-001",
        "req_id": None,
        "title": task.title,
        "discipline": "tech",
        "rigidity": "AUTO",
        "versions": [],
        "feedback": "" if feedback is None else feedback,
        "write_scope": ["game/"],
        "depends_on": [],
        "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "交付可运行 HTML5 工程骨架"}],
        "god_reject_count": 0,
        "machine_gap_count": 0,
        "autorun_retry_count": 0,
    }


class TestArtifactTextAndReviewInput(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_review_text_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_artifact_file_embeds_text_for_web_sources_and_truncates_large_text(self) -> None:
        for rel in (
            "game/index.html",
            "game/styles.css",
            "game/src/main.js",
            "game/tools/build_check.mjs",
        ):
            raw = WEB_FILES[rel].encode("utf-8")
            entry = artifact_file(rel, stable_json_sha256(rel), raw)
            self.assertIn("text", entry, rel)
            self.assertTrue(entry["text"].strip(), rel)
            self.assertEqual(artifact_bytes(entry), raw, rel)
            self.assertEqual(artifact_text_excerpt(entry, limit=4000), entry["text"][:4000], rel)

        big = ("x" * (70 * 1024) + "\n").encode("utf-8")
        big_entry = artifact_file("game/src/big.js", stable_json_sha256("big"), big)
        self.assertTrue(big_entry.get("text_truncated"))
        self.assertEqual(len(big_entry["text"]), 64 * 1024)
        self.assertIn("content_b64", big_entry)
        self.assertEqual(artifact_bytes(big_entry), big)

        legacy = {
            "path": "game/index.html",
            "sha256": stable_json_sha256("legacy"),
            "content_b64": base64.b64encode(b"<html>LEGACY_BODY</html>").decode("ascii"),
        }
        self.assertEqual(artifact_text_excerpt(legacy, limit=4000), "<html>LEGACY_BODY</html>")

    def test_produce_review_input_has_non_empty_excerpts_and_ai_review_passes(self) -> None:
        rt = _runtime(self.root)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        bundle = rt._bundles[PROJECT]
        calls = _FakeCalls()
        artifact = rt.service._produce(
            session,
            bundle,
            {"items": {}},
            _tech_item(session),
            {"per_attempt_call_cap": 20},
            agent=_make_producer(),
            reviewer=_make_reviewer(),
            calls=calls,
            review_lock=threading.Lock(),
        )
        checks = {check["check_id"]: check for check in artifact["checks"]}
        self.assertEqual(checks["TECH.L1.v1"]["result"], "PASS", checks["TECH.L1.v1"])
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "PASS", checks["AI.REVIEW.v1"])

        review_contexts = [ctx for instructions, ctx in calls.contexts if "独立核对" in instructions]
        self.assertEqual(len(review_contexts), 1)
        review_files = {f["path"]: f for f in review_contexts[0]["files"]}
        for rel in ("game/index.html", "game/styles.css", "game/src/main.js", "game/tools/build_check.mjs"):
            self.assertTrue(review_files[rel]["text_excerpt"], rel)
        self.assertIn("MARKER_MAIN_JS", review_files["game/src/main.js"]["text_excerpt"])
        self.assertIn("MARKER_BUILD_MJS", review_files["game/tools/build_check.mjs"]["text_excerpt"])
        self.assertIn("MARKER_CSS", review_files["game/styles.css"]["text_excerpt"])

    def test_review_input_decodes_content_b64_when_text_field_missing(self) -> None:
        rt = _runtime(self.root)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        bundle = rt._bundles[PROJECT]
        real_artifact_file = artifact_file

        def _legacy_artifact_file(path, sha256, raw, **kwargs):
            entry = real_artifact_file(path, sha256, raw, **kwargs)
            if "text" in entry:
                entry.pop("text")
                entry["content_b64"] = base64.b64encode(raw).decode("ascii")
            return entry

        calls = _FakeCalls()
        with patch("execution_plane.service.artifact_file", side_effect=_legacy_artifact_file):
            artifact = rt.service._produce(
                session,
                bundle,
                {"items": {}},
                _tech_item(session),
                {"per_attempt_call_cap": 20},
                agent=_make_producer(),
                reviewer=_make_reviewer(),
                calls=calls,
                review_lock=threading.Lock(),
            )
        checks = {check["check_id"]: check for check in artifact["checks"]}
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "PASS", checks["AI.REVIEW.v1"])
        review_context = next(ctx for instructions, ctx in calls.contexts if "独立核对" in instructions)
        for f in review_context["files"]:
            if f["path"].endswith((".html", ".css", ".js", ".mjs")):
                self.assertTrue(f["text_excerpt"], f["path"])


class TestFeedbackNormalization(unittest.TestCase):
    def test_feedback_helper_normalizes_str_and_list(self) -> None:
        self.assertEqual(_feedback_list("修复主流程缺陷"), ["修复主流程缺陷"])
        self.assertEqual(_feedback_list(""), [])
        self.assertEqual(_feedback_list(["A", "B"]), ["A", "B"])
        self.assertEqual(_feedback_list("   "), [])

    def test_produce_previous_feedback_accepts_legacy_string_and_list(self) -> None:
        with tempfile.TemporaryDirectory(prefix="l3_feedback_") as tmp:
            rt = _runtime(Path(tmp))
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
            bundle = rt._bundles[PROJECT]
            for raw_feedback, expected in (
                ("修复缺陷A", ["修复缺陷A"]),
                (["修复缺陷A", "修复缺陷B"], ["修复缺陷A", "修复缺陷B"]),
            ):
                with self.subTest(feedback=raw_feedback):
                    calls = _FakeCalls()
                    rt.service._produce(
                        session,
                        bundle,
                        {"items": {}},
                        _tech_item(session, feedback=raw_feedback),
                        {"per_attempt_call_cap": 20},
                        agent=_make_producer(),
                        reviewer=_make_reviewer(),
                        calls=calls,
                        review_lock=threading.Lock(),
                    )
                    producer_context = calls.contexts[0][1]
                    self.assertEqual(producer_context["previous_feedback"], expected)


class TestAutorunRetryLimit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_autorun_limit_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_autorun_stops_after_bounded_screen_rejected_retries(self) -> None:
        rt = _runtime(
            self.root,
            execution_templates=[str(XIYOU_TPL)],
            execution_autorun={"max_item_retries": 1},
        )
        session = rt.load_handoff(FIXTURE)
        session.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        session.tasks["TECH-001"].last_commit = "a" * 40
        roster = rt.ai_settings(PROJECT)["roster"]
        roster["mode"] = "api"
        for agent in roster["producers"]:
            agent.update(provider="magpie", model="fake-producer")
        for agent in roster["reviewers"].values():
            agent.update(provider="magpie", model="fake-reviewer")
        for role in ("dispatch", "merge"):
            roster[role].update(provider="magpie", model=f"fake-{role}")
        revision = rt.ai_settings(PROJECT)["revision"]
        rt.ai_settings(PROJECT, {"revision": revision, "roster": roster})
        rt.service.command(
            session,
            rt._bundles[PROJECT],
            "dispatch",
            {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": FIRST_PILOT},
            prepare_ai=False,
        )

        producer_calls = {"SYS-001": 0, "NAR-001": 0}
        nar_input = "game/data/narrative/nar-001/index.yaml"

        def _fake_call(self, spec, instructions, context):
            self.count += 1
            self.last_used_fallback = False
            self.last_model_used = spec.model
            if "独立核对" in instructions:
                return {"passed": True, "reason": "验收通过。"}
            if "集成顺序" in instructions:
                items = context.get("items") or {}
                order = []
                while len(order) < len(items):
                    for tid, item in items.items():
                        if tid not in order and set(item.get("depends_on") or []) <= set(order):
                            order.append(tid)
                return {"order": order, "summary": "按依赖合流。"}
            tid = context.get("task_id")
            producer_calls[tid] = producer_calls.get(tid, 0) + 1
            if tid == "NAR-001":
                # 故意输出非法 YAML 触发 L1 SCREEN_REJECTED（不进入付费验收调用）。
                return {"files": [{"path": nar_input, "content": "items: [\n"}]}
            with tempfile.TemporaryDirectory() as directory:
                worker_root = Path(directory)
                manifest = MockWorker("test").run(context, worker_root, 10).manifest
                return {
                    "files": [
                        {"path": entry.path, "content": (worker_root / entry.path).read_text(encoding="utf-8")}
                        for entry in manifest.files
                    ]
                }

        with patch.object(Calls, "call", new=_fake_call):
            first = rt.autorun_group(PROJECT, group_id=FIRST_PILOT, approve_pending=True, allow_live=True)
            nar_submits = [
                s for s in first["steps"] if s.get("action") == "submit" and s.get("task_id") == "NAR-001"
            ]
            self.assertEqual(len(nar_submits), 2, first["steps"])
            # 每轮 submit = 生产 + R-03 受限修复 + 1 次纠错重投 = 3 次，2 轮共 6 次（L1 早失败未消耗评审预算，max_calls=4 内生效）。
            self.assertEqual(producer_calls["NAR-001"], 6)
            self.assertTrue(first.get("stopped_reason"), first)
            self.assertIn("NAR-001", first["stopped_reason"])
            item = first["snapshot"]["groups"][FIRST_PILOT]["items"]["NAR-001"]
            # 同错误指纹/产物无变化连续 2 次 → 收敛硬闸挂起待人工，
            # approve_pending 自动审批不得重开（2026-12-21 修复轮 D）。
            self.assertEqual(item["state"], "WAITING_DISPOSITION")
            self.assertEqual(item["blocking"]["kind"], "convergence_gate")
            self.assertEqual(item["autorun_retry_count"], 1)
            self.assertFalse(item["can_claim"])

            second = rt.autorun_group(PROJECT, group_id=FIRST_PILOT, approve_pending=True, allow_live=True)
            self.assertTrue(second.get("stopped_reason"), second)
            self.assertEqual(producer_calls["NAR-001"], 6)
            self.assertFalse(
                [s for s in second["steps"] if s.get("action") == "submit" and s.get("task_id") == "NAR-001"],
                second["steps"],
            )


class TestRedispatchAfterRework(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_redispatch_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_redispatchable_group_classification(self) -> None:
        self.assertTrue(ExecutionService._redispatchable_group({"delivery": {"status": "TECH_REJECTED"}}))
        self.assertTrue(ExecutionService._redispatchable_group({
            "delivery": None, "candidate": None, "items": {"T": {"state": "REJECTED_BY_GOD"}},
        }))
        self.assertFalse(ExecutionService._redispatchable_group({"delivery": {"status": "MILESTONE_ACTIVE"}}))
        self.assertFalse(ExecutionService._redispatchable_group({"delivery": {"status": "TECH_ACCEPTED"}}))
        self.assertFalse(ExecutionService._redispatchable_group({
            "delivery": None, "items": {"T": {"state": "EXECUTING"}},
        }))
        self.assertFalse(ExecutionService._redispatchable_group({
            "delivery": None, "candidate": {"candidate_id": "c"}, "items": {"T": {"state": "APPROVED"}},
        }))
        self.assertFalse(ExecutionService._redispatchable_group({
            "delivery": None, "pending_review": {"review_id": "r"}, "items": {"T": {"state": "REJECTED_BY_GOD"}},
        }))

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

    def test_group_dispatched_replaces_reworked_authorization_and_rejects_active(self) -> None:
        rt = _runtime(self.root, execution_http_bridge=True)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        bundle = rt._bundles[PROJECT]
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            draft = rt.service._draft(session, bundle)
            plan = {**draft, "dispatched": {}}
            rt.service._save(db, key, plan)
        self.assertIsNotNone(plan)
        revision_seq = plan["revision_seq"]
        attachment = {
            "handoff_dir": str(FIXTURE),
            "engine_plugin_id": "html5-web",
            "engine_selection_source": "test",
            "baseline": "test-baseline",
            "head_commit": "0" * 40,
            "tech_commit": None,
            "external_tasks": {},
            "write_scopes": {"TECH-001": ["game/"]},
            "task_contexts": {"TECH-001": {"task_id": "TECH-001"}},
        }
        auth1 = str(uuid4())
        self._send(rt, session, bundle, "group_dispatched", {
            "group_id": BOOT, "group_kind": "bootstrap", "authorization_id": auth1,
            "revision_seq": revision_seq,
        }, attachment, 1)
        snap1 = rt.get_snapshot(PROJECT)["groups"][BOOT]
        self.assertEqual(snap1["manifest"]["authorization_id"], auth1)
        self.assertEqual(snap1["items"]["TECH-001"]["state"], "QUEUED")

        # G2 rework control: item becomes REJECTED_BY_GOD with guidance stored as list[str].
        self._send(rt, session, bundle, "execution_control", {
            "action": "REWORK_TASK", "reason": "修复主流程缺陷", "target_task_ids": ["TECH-001"],
        }, {}, 2)
        snap2 = rt.get_snapshot(PROJECT)["groups"][BOOT]
        reworked = snap2["items"]["TECH-001"]
        self.assertEqual(reworked["state"], "REJECTED_BY_GOD")
        self.assertEqual(reworked["feedback"], ["修复主流程缺陷"])
        self.assertIsNone(reworked["claim"])

        # Simulate a stale claim left on the old authorization; replacement must clear it.
        with closing(rt.service._connect()) as db, db:
            plan = rt.service._load(db, key)
            plan["dispatched"][BOOT]["items"]["TECH-001"]["claim"] = {
                "generation": 7, "token": "stale-token", "expires_at": 9999999999.0,
            }
            rt.service._save(db, key, plan)

        auth2 = str(uuid4())
        self._send(rt, session, bundle, "group_dispatched", {
            "group_id": BOOT, "group_kind": "bootstrap", "authorization_id": auth2,
            "revision_seq": revision_seq,
        }, attachment, 3)
        snap3 = rt.get_snapshot(PROJECT)["groups"][BOOT]
        self.assertEqual(snap3["manifest"]["authorization_id"], auth2)
        self.assertEqual(snap3["authorization_epoch"], 2)
        self.assertEqual(snap3["superseded_authorizations"], [auth1])
        fresh = snap3["items"]["TECH-001"]
        self.assertEqual(fresh["state"], "QUEUED")
        self.assertIsNone(fresh["claim"])
        self.assertEqual(fresh["feedback"], ["修复主流程缺陷"])
        self.assertEqual(fresh["autorun_retry_count"], 0)

        # An active/in-progress group must still conflict (409 ERR_EXEC_CONFLICT).
        with closing(rt.service._connect()) as db, db:
            plan = rt.service._load(db, key)
            plan["dispatched"][BOOT]["items"]["TECH-001"]["state"] = "EXECUTING"
            plan["dispatched"][BOOT]["items"]["TECH-001"]["claim"] = {
                "generation": 8, "token": "active-token", "expires_at": 9999999999.0,
            }
            rt.service._save(db, key, plan)
        with self.assertRaises(OrchestratorError) as raised:
            self._send(rt, session, bundle, "group_dispatched", {
                "group_id": BOOT, "group_kind": "bootstrap", "authorization_id": str(uuid4()),
                "revision_seq": revision_seq,
            }, attachment, 4)
        self.assertEqual(raised.exception.code, "ERR_EXEC_CONFLICT")
        self.assertIn("已有授权或规格升级", raised.exception.message)
        self.assertEqual(rt.get_snapshot(PROJECT)["groups"][BOOT]["manifest"]["authorization_id"], auth2)


if __name__ == "__main__":
    unittest.main()

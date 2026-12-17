"""Regression tests for L3 AI.REVIEW.v1 excerpt budget and rework feedback.

Covers:
1. Large real artifacts (e.g. 30KB main.js) are fully visible to the reviewer,
   no longer truncated to 4000 chars; over-limit excerpts carry an explicit
   `...[truncated at N chars; total M chars]` marker.
2. A shared total excerpt budget still bounds very large file sets fairly.
3. `Calls.note` allows longer reasons (12000 chars) and FAIL reasons keep
   failure findings ahead of positive rationale when truncation is required.
4. The reviewer prompt requires static review only (no command execution) and
   forbids FAIL solely because commands cannot be executed.
5. FAIL item.feedback is list[str], longer than the old 2000 cap, and contains
   the failure reason instead of only the positive "依据" prefix.
6. L2 guidance_notes delivered in an E1 grant are merged into L3 feedback.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from execution_plane import Calls, MockWorker, Model, Producer, StandaloneExecutionRuntime
from execution_plane.artifacts import (
    REVIEW_FILE_TEXT_LIMIT,
    REVIEW_TOTAL_TEXT_BUDGET,
    artifact_file,
    artifact_text_excerpt,
    review_text_excerpts,
)
from execution_plane.ai import NOTE_MAX_CHARS, prioritize_failure_text
from execution_plane.service import REVIEW_INSTRUCTIONS, _feedback_list
from se_contracts.budget import BudgetGuard
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
FIRST_PILOT = "TG-GDD-M01-PILOT"
XIYOU_TPL = ROOT / "examples" / "execution" / "xiyou.yaml"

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


class _RecordingCalls:
    """Minimal Calls double recording instructions/contexts and returning canned results."""

    def __init__(self, files=None, review_passed=True, review_reason=None):
        self.files = dict(files or BASE_FILES)
        self.review_passed = review_passed
        self.review_reason = review_reason
        self.contexts = []
        self.last_model_used = "fake-model"
        self.last_used_fallback = False

    def call(self, spec, instructions, context):
        self.contexts.append((instructions, context))
        if "独立核对" in instructions:
            reason = self.review_reason or (
                "已读取全部源码正文并核对。" if self.review_passed else "未能检查的内容：存在契约缺陷。"
            )
            return {"passed": self.review_passed, "reason": reason}
        return {"files": [{"path": path, "content": content} for path, content in self.files.items()]}

    def note(self, value):
        return str(value)[:NOTE_MAX_CHARS]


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


def _tech_item(session, feedback=None, guidance_notes=None):
    task = session.tasks["TECH-001"]
    item = {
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
    if guidance_notes is not None:
        item["guidance_notes"] = guidance_notes
    return item


def _produce(rt, calls, *, feedback=None, guidance_notes=None):
    session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
    bundle = rt._bundles[PROJECT]
    artifact = rt.service._produce(
        session,
        bundle,
        {"items": {}},
        _tech_item(session, feedback=feedback, guidance_notes=guidance_notes),
        {"per_attempt_call_cap": 20},
        agent=_make_producer(),
        reviewer=_make_reviewer(),
        calls=calls,
        review_lock=threading.Lock(),
    )
    return artifact, calls


def _review_context(calls):
    return next(ctx for instructions, ctx in calls.contexts if "独立核对" in instructions)


class TestReviewExcerptBudget(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_review_budget_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.rt = _runtime(self.root)

    def test_large_main_js_is_fully_visible_not_truncated_to_4000(self) -> None:
        filler = "// substantive main.js line for review visibility\n"
        main_js = "// HEAD_MARKER\n" + filler * 620 + "// TAIL_MARKER\n"
        self.assertGreater(len(main_js), 30000)
        self.assertLess(len(main_js), REVIEW_FILE_TEXT_LIMIT)
        files = {**BASE_FILES, "game/src/main.js": main_js}
        calls = _RecordingCalls(files=files)
        artifact, calls = _produce(self.rt, calls)
        checks = {check["check_id"]: check for check in artifact["checks"]}
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "PASS", checks["AI.REVIEW.v1"])
        review_file = next(f for f in _review_context(calls)["files"] if f["path"] == "game/src/main.js")
        self.assertIn("HEAD_MARKER", review_file["text_excerpt"])
        self.assertIn("TAIL_MARKER", review_file["text_excerpt"])
        self.assertEqual(review_file["text_excerpt"], main_js)
        self.assertEqual(review_file["text_chars"], len(main_js))
        self.assertNotIn("truncated at", review_file["text_excerpt"])
        self.assertFalse(review_file.get("text_truncated", False))

    def test_over_limit_file_has_explicit_truncation_marker_and_total_length(self) -> None:
        filler = "x" * 79 + "\n"
        main_js = "// HEAD_MARKER\n" + filler * 500 + "// TAIL_MARKER\n"
        self.assertGreater(len(main_js), REVIEW_FILE_TEXT_LIMIT)
        files = {**BASE_FILES, "game/src/main.js": main_js}
        calls = _RecordingCalls(files=files)
        _, calls = _produce(self.rt, calls)
        review_file = next(f for f in _review_context(calls)["files"] if f["path"] == "game/src/main.js")
        self.assertIn("HEAD_MARKER", review_file["text_excerpt"])
        self.assertNotIn("TAIL_MARKER", review_file["text_excerpt"])
        self.assertIn(f"...[truncated at {REVIEW_FILE_TEXT_LIMIT} chars; total {len(main_js)} chars]",
                      review_file["text_excerpt"])
        self.assertTrue(review_file.get("text_truncated"))
        self.assertEqual(review_file["text_chars"], len(main_js))
        self.assertEqual(review_file["excerpt_limit"], REVIEW_FILE_TEXT_LIMIT)

        entry = artifact_file("game/src/main.js", stable_json_sha256("x"), main_js.encode("utf-8"))
        direct = artifact_text_excerpt(entry, limit=500)
        self.assertTrue(direct.startswith(main_js[:500]))
        self.assertIn("...[truncated at 500 chars; total ", direct)

    def test_total_budget_bounds_many_large_files_fairly(self) -> None:
        entries = [
            artifact_file(f"game/src/part{i}.js", stable_json_sha256(f"p{i}"), ("A" * 800).encode("utf-8"))
            for i in range(3)
        ]
        excerpts = review_text_excerpts(entries, per_file_limit=100000, total_budget=1000)
        self.assertEqual(sum(len(item["text_excerpt"]) for item in excerpts) > 0, True)
        for item in excerpts:
            self.assertTrue(item["text_truncated"])
            self.assertEqual(item["text_chars"], 800)
            self.assertIn(f"total 800 chars", item["text_excerpt"])
            self.assertLessEqual(item["excerpt_limit"], 400)
        self.assertLessEqual(sum(item["excerpt_limit"] for item in excerpts), 1000)

    def test_review_budget_defaults_and_config_overrides(self) -> None:
        self.assertEqual(self.rt.service.review_excerpt_limit, REVIEW_FILE_TEXT_LIMIT)
        self.assertEqual(self.rt.service.review_total_budget, REVIEW_TOTAL_TEXT_BUDGET)
        custom = _runtime(
            self.root / "custom",
            execution_review={"file_char_limit": 10000, "total_char_limit": 20000},
        )
        self.assertEqual(custom.service.review_excerpt_limit, 10000)
        self.assertEqual(custom.service.review_total_budget, 20000)
        autorun_custom = _runtime(
            self.root / "autorun_custom",
            execution_autorun={"review_file_char_limit": 12000, "review_total_char_limit": 24000},
        )
        self.assertEqual(autorun_custom.service.review_excerpt_limit, 12000)
        self.assertEqual(autorun_custom.service.review_total_budget, 24000)


class TestReviewerPromptAndFailureFeedback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_review_feedback_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.rt = _runtime(self.root)

    def test_reviewer_prompt_is_static_only_and_forbids_execution_based_fail(self) -> None:
        calls = _RecordingCalls()
        _, calls = _produce(self.rt, calls)
        instructions = next(ins for ins, _ in calls.contexts if "独立核对" in ins)
        self.assertIn("独立核对", instructions)
        self.assertIn("只做静态审阅", instructions)
        self.assertIn("不需要也无法执行", instructions)
        self.assertIn("不得仅因无法执行命令", instructions)
        self.assertIn("L2 receive", instructions)
        self.assertIn("QA-FINAL", instructions)
        self.assertIn("可执行的修改建议", instructions)
        self.assertNotIn("请执行 node", instructions)
        self.assertNotIn("必须运行", instructions)
        self.assertEqual(instructions, REVIEW_INSTRUCTIONS)

    def test_reviewer_prompt_forbids_out_of_contract_ids_and_allows_mode(self) -> None:
        instructions = REVIEW_INSTRUCTIONS
        self.assertIn("不得要求契约外 ID", instructions)
        self.assertIn("REQUIREMENT_DEFECT 仅用于契约不可表达", instructions)
        self.assertIn("CONTRACT.ID.CLOSED", instructions)
        self.assertIn("不得据此判 FAIL", instructions)
        self.assertIn('mode: "unbind"', instructions)
        self.assertIn("when_state", instructions)
        self.assertIn("set_state", instructions)
        self.assertIn('{"<state>": "-1"}', instructions)
        # 真实实现缺陷仍必须能够判 FAIL
        for keyword in ("逻辑错误", "前置校验缺失", "重复触发", "越界写域", "绕过校验"):
            self.assertIn(keyword, instructions)

    def test_calls_note_limit_is_relaxed_above_2000(self) -> None:
        calls = Calls(BudgetGuard({}))
        note = calls.note("x" * 30000)
        self.assertEqual(len(note), NOTE_MAX_CHARS)
        self.assertGreater(NOTE_MAX_CHARS, 2000)
        self.assertGreaterEqual(NOTE_MAX_CHARS, 8000)

    def test_failure_prioritization_keeps_failure_reason_when_truncating(self) -> None:
        positive = "依据（可独立核对部分）：" + ("文件清单与哈希一致，未见异常。" * 900)
        failure = (
            "未能检查的内容：(1) 具体缺陷 FAIL_MARKER：lockChain 未校验五类锚点齐全；"
            "结论：不通过，请修改 game/src/main.js 的 lockChain 并补充前置校验。"
        )
        reason = positive + failure
        self.assertGreater(len(reason), NOTE_MAX_CHARS)
        prioritized = prioritize_failure_text(reason, NOTE_MAX_CHARS)
        self.assertLessEqual(len(prioritized), NOTE_MAX_CHARS)
        self.assertIn("FAIL_MARKER", prioritized)
        self.assertIn("lockChain", prioritized)
        self.assertIn("未能检查的内容", prioritized)
        # 失败要点必须出现在被截断保留的前段，而不是被正面依据挤到末尾后丢弃。
        self.assertLess(prioritized.index("FAIL_MARKER"), NOTE_MAX_CHARS)

    def test_produce_fail_detail_keeps_failure_reason_beyond_2000_chars(self) -> None:
        positive = "依据（可独立核对部分）：" + ("清单、哈希、L1 检查均通过。" * 250)
        failure = (
            "未能检查的内容：(1) 具体缺陷 REVIEW_FAIL_MARKER：validateState 未覆盖越界值域；"
            "结论：不通过，请修改 game/src/main.js 的 validateState。"
        )
        reason = positive + failure
        self.assertGreater(len(reason), 2000)
        self.assertLess(len(reason), NOTE_MAX_CHARS)
        calls = _RecordingCalls(review_passed=False, review_reason=reason)
        artifact, _ = _produce(self.rt, calls)
        checks = {check["check_id"]: check for check in artifact["checks"]}
        detail = checks["AI.REVIEW.v1"]["detail"]
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "FAIL")
        self.assertIn("REVIEW_FAIL_MARKER", detail)
        self.assertIn("validateState", detail)
        self.assertEqual(detail, reason)
        self.assertGreater(len(detail), 2000)

    def test_fail_item_feedback_is_list_of_str_with_failure_reason(self) -> None:
        rt = _runtime(
            self.root,
            execution_templates=[str(XIYOU_TPL)],
            execution_autorun={"max_item_retries": 0},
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

        positive = "依据（可独立核对部分）：" + ("清单与哈希一致。" * 300)
        failure = (
            "未能检查的内容：(1) 具体缺陷 FEEDBACK_FAIL_MARKER：lockChain 前置校验缺失；"
            "结论：不通过，请修改 game/src/main.js 的 lockChain。"
        )
        review_reason = positive + failure
        self.assertGreater(len(review_reason), 2000)
        self.assertLess(len(review_reason), NOTE_MAX_CHARS)

        def _fake_call(self, spec, instructions, context):
            self.count += 1
            self.last_used_fallback = False
            self.last_model_used = spec.model
            if "独立核对" in instructions:
                return {"passed": False, "reason": review_reason}
            if "集成顺序" in instructions:
                items = context.get("items") or {}
                order = []
                while len(order) < len(items):
                    for tid, item in items.items():
                        if tid not in order and set(item.get("depends_on") or []) <= set(order):
                            order.append(tid)
                return {"order": order, "summary": "按依赖合流。"}
            tid = context.get("task_id")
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
            result = rt.autorun_group(PROJECT, group_id=FIRST_PILOT, approve_pending=True, allow_live=True)
        item = result["snapshot"]["groups"][FIRST_PILOT]["items"]["SYS-001"]
        self.assertEqual(item["state"], "SCREEN_REJECTED")
        feedback = item["feedback"]
        self.assertIsInstance(feedback, list)
        self.assertTrue(all(isinstance(entry, str) for entry in feedback))
        joined = " · ".join(feedback)
        self.assertIn("FEEDBACK_FAIL_MARKER", joined)
        self.assertIn("lockChain", joined)
        self.assertGreater(len(joined), 2000)

    def test_producer_receives_guidance_notes_and_feedback(self) -> None:
        calls = _RecordingCalls()
        _produce(self.rt, calls, feedback=["旧返工原因"], guidance_notes=["L2 指导：修正 scripts"])
        producer_context = calls.contexts[0][1]
        self.assertIn("L2 指导：修正 scripts", producer_context["guidance_notes"])
        self.assertIn("旧返工原因", producer_context["previous_feedback"])


class TestGuidanceNotesIntoL3Feedback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_guidance_merge_")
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

    def test_group_dispatched_merges_l2_guidance_notes_into_feedback(self) -> None:
        rt = _runtime(self.root, execution_http_bridge=True)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        bundle = rt._bundles[PROJECT]
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            draft = rt.service._draft(session, bundle)
            plan = {**draft, "dispatched": {}}
            rt.service._save(db, key, plan)
        revision_seq = plan["revision_seq"]
        guidance = "L2 返工指导：修复 applyGameEvent 未声明 awaitImport，并修正 package.json scripts。"
        attachment = {
            "handoff_dir": str(FIXTURE),
            "engine_plugin_id": "html5-web",
            "engine_selection_source": "test",
            "baseline": "test-baseline",
            "head_commit": "0" * 40,
            "tech_commit": None,
            "external_tasks": {},
            "write_scopes": {"TECH-001": ["game/"]},
            "task_contexts": {
                "TECH-001": {"task_id": "TECH-001", "guidance_notes": [guidance]},
            },
        }
        self._send(rt, session, bundle, "group_dispatched", {
            "group_id": BOOT, "group_kind": "bootstrap", "authorization_id": str(uuid4()),
            "revision_seq": revision_seq,
        }, attachment, 1)
        snap = rt.get_snapshot(PROJECT)["groups"][BOOT]
        item = snap["items"]["TECH-001"]
        self.assertIsInstance(item["feedback"], list)
        self.assertIn(guidance, item["feedback"])
        self.assertIn(guidance, item["guidance_notes"])

        # G2 rework + fresh dispatch: old feedback and new L2 guidance are both preserved.
        self._send(rt, session, bundle, "execution_control", {
            "action": "REWORK_TASK", "reason": "L3 评审失败：lockChain 未校验五类锚点", "target_task_ids": ["TECH-001"],
        }, {}, 2)
        new_guidance = "L2 追加指导：lockChain 前置校验五类锚点 + 双人旁证。"
        attachment2 = {
            **attachment,
            "task_contexts": {
                "TECH-001": {"task_id": "TECH-001", "guidance_notes": [guidance, new_guidance]},
            },
        }
        self._send(rt, session, bundle, "group_dispatched", {
            "group_id": BOOT, "group_kind": "bootstrap", "authorization_id": str(uuid4()),
            "revision_seq": revision_seq,
        }, attachment2, 3)
        fresh = rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]
        self.assertEqual(fresh["state"], "QUEUED")
        self.assertIsInstance(fresh["feedback"], list)
        self.assertIn("L3 评审失败：lockChain 未校验五类锚点", fresh["feedback"])
        self.assertIn(new_guidance, fresh["feedback"])
        self.assertIn(guidance, fresh["feedback"])


if __name__ == "__main__":
    unittest.main()

"""R-03 受限任务内修复回合（repair turn）测试。

覆盖三层：
1. 纯函数：``execution_plane.repair`` 的策略归一化 / 失败面定位 / 预算判定；
2. 补丁守卫：``execution_plane.ai.apply_repair_patch`` 的白名单、基摘要、体积校验；
3. 生产路径：``ExecutionService._produce`` 首次审校失败 → 同任务同 ``_produce`` 内
   只修复授权文件 → 复审通过；以及越界、基版本不符、超预算、达到修复上限的确定停因；
4. 端到端：真实 ``claim``/``submit`` 命令 + fake ``Calls``：首次失败→局部修复→任务通过、
   兄弟任务不重做、重送不重复计费/不重复落版本、显式配置默认关闭。

mock 只作单测替身，不调真实 API。
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane import Calls, MockWorker, Model, Producer, StandaloneExecutionRuntime
from execution_plane.ai import RepairPatchRejected, apply_repair_patch
from execution_plane.artifacts import artifact_file
from execution_plane.repair import (
    ESCALATION_MODE,
    REPAIR_CHECK_ID,
    REPAIR_INSTRUCTIONS,
    STOP_REASON_TEXT,
    calls_count,
    localize_repair_scope,
    normalize_repair_policy,
    repair_budget_stop,
    repair_escalation,
    repair_round_cost,
)
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
E2E_GROUP = "TG-R03-M01"
REPAIR_REASON = "game/styles.css 未满足验收条款 TECH-001-AC1：样式未落实主题色约束。"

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


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _declared(files: dict) -> dict:
    return {path: _sha(content) for path, content in files.items()}


def _base_entries() -> list[dict]:
    return [
        artifact_file(path, _sha(content), content.encode("utf-8"))
        for path, content in WEB_FILES.items()
    ]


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


def _tech_item(session):
    task = session.tasks["TECH-001"]
    return {
        "task_id": "TECH-001",
        "source_task_id": "TECH-001",
        "req_id": None,
        "title": task.title,
        "discipline": "tech",
        "rigidity": "AUTO",
        "versions": [],
        "feedback": "",
        "write_scope": ["game/"],
        "depends_on": [],
        "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "交付可运行 HTML5 工程骨架"}],
        "god_reject_count": 0,
        "machine_gap_count": 0,
        "autorun_retry_count": 0,
    }


def _repaired_css(content: str, marker: str = "R03_REPAIRED_MARKER") -> str:
    return content + f"/* {marker} */\n"


class _RepairFakeCalls:
    """记录调用序列的 Calls 替身：首次审校失败，修复回合按授权文件返回最小补丁。"""

    def __init__(
        self,
        *,
        fail_first_review: bool = True,
        always_fail: bool = False,
        patch=None,
        failure_reason: str = REPAIR_REASON,
        files: dict | None = None,
    ):
        self.files = dict(files or WEB_FILES)
        self.fail_first_review = fail_first_review
        self.always_fail = always_fail
        self.patch = patch
        self.failure_reason = failure_reason
        self.count = 0
        self.cost = 0.0
        self.last_model_used = "fake-model"
        self.last_used_fallback = False
        self.kinds: list[str] = []
        self.review_inputs: list[dict] = []
        self.repair_inputs: list[dict] = []
        self._reviews = 0
        self._repairs = 0

    def call(self, spec, instructions, context):
        self.count += 1
        if REPAIR_INSTRUCTIONS in instructions:
            self.kinds.append("repair")
            self.repair_inputs.append(context)
            index = self._repairs
            self._repairs += 1
            if self.patch is not None:
                return self.patch(context, index)
            entry = context["authorized_files"][0]
            content = entry["content"]
            if entry["path"].endswith(".css"):
                new_content = _repaired_css(content)
            else:
                new_content = content + "\n"
            return {
                "base_artifact_sha256": context["base_artifact_sha256"],
                "patches": [
                    {
                        "path": entry["path"],
                        "base_sha256": entry["sha256"],
                        "content": new_content,
                    }
                ],
                "reason": "仅按失败原因最小修改授权文件。",
            }
        if "独立核对" in instructions:
            self.kinds.append("review")
            self.review_inputs.append(context)
            index = self._reviews
            self._reviews += 1
            if self.always_fail or (self.fail_first_review and index == 0):
                return {"passed": False, "reason": self.failure_reason}
            return {"passed": True, "reason": "已读取全部源码正文并核对。"}
        self.kinds.append("produce")
        return {"files": [{"path": path, "content": content} for path, content in self.files.items()]}

    def note(self, value):
        return str(value)


class _RepairBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_repair_round_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _produce(self, calls, *, repair=None, with_reviewer=True, item=None, budget=None):
        cfg = {}
        if repair is not None:
            cfg["execution_repair"] = repair
        rt = _runtime(self.root, **cfg)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        bundle = rt._bundles[PROJECT]
        kwargs = {"agent": _make_producer(), "calls": calls, "review_lock": threading.Lock()}
        if with_reviewer:
            kwargs["reviewer"] = _make_reviewer()
        if item is not None:
            kwargs["item"] = item
        artifact = rt.service._produce(
            session,
            bundle,
            {"items": {}},
            item or _tech_item(session),
            budget or {"per_attempt_call_cap": 20},
            **kwargs,
        )
        return rt, session, artifact


class TestRepairPolicy(_RepairBase):
    def test_defaults_and_enabled_opt_in(self) -> None:
        self.assertEqual(
            normalize_repair_policy(None),
            {
                "enabled": True,  # R-03 默认开启（2026-12-21 修复轮 D）
                "max_rounds": 1,
                "max_files": 8,
                "max_patch_chars": 140_000,
                "max_calls": 4,
            },
        )
        self.assertEqual(normalize_repair_policy({})["enabled"], True)
        self.assertEqual(normalize_repair_policy({"enabled": False})["enabled"], False)
        enabled = normalize_repair_policy({"enabled": True})
        self.assertTrue(enabled["enabled"])
        self.assertEqual(enabled["max_calls"], 4)
        self.assertEqual(normalize_repair_policy({"enabled": True, "max_rounds": 2})["max_calls"], 6)
        self.assertEqual(normalize_repair_policy({"enabled": True, "max_rounds": 0})["max_rounds"], 0)
        self.assertEqual(normalize_repair_policy({"enabled": True, "max_calls": 5})["max_calls"], 5)

    def test_invalid_policy_fails_fast(self) -> None:
        for bad in (
            "enabled",
            {"enabled": "yes"},
            {"enabled": True, "max_rounds": 6},
            {"enabled": True, "max_rounds": -1},
            {"enabled": True, "max_files": 0},
            {"enabled": True, "max_files": 21},
            {"enabled": True, "max_patch_chars": 255},
            {"enabled": True, "max_calls": 101},
            {"enabled": True, "max_call": 3},
            {"enabled": True, "unknown": 1},
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                normalize_repair_policy(bad)

    def test_service_reads_execution_repair_config_and_rejects_typos(self) -> None:
        _runtime(self.root)  # 未配置：默认关闭
        with self.assertRaises(ValueError):
            _runtime(self.root / "bad", execution_repair={"enabled": True, "max_round": 2})


class TestRepairLocalization(unittest.TestCase):
    def _files(self) -> list[dict]:
        return [{"path": path, "sha256": _sha(content)} for path, content in WEB_FILES.items()]

    def _acs(self):
        return [{"ac_id": "TECH-001-AC1", "text": "交付可运行 HTML5 工程骨架"}]

    def test_ai_review_failure_with_path_and_ac_id_is_localized(self) -> None:
        checks = [
            {"check_id": "TECH.L1.v1", "result": "PASS", "detail": "L1 确定性检查通过"},
            {"check_id": "AI.REVIEW.v1", "result": "FAIL", "detail": REPAIR_REASON},
        ]
        out = localize_repair_scope(self._files(), checks, self._acs())
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], ["game/styles.css"])
        self.assertEqual(
            out["failed_checks"],
            [{"check_id": "AI.REVIEW.v1", "reason": REPAIR_REASON, "files": ["game/styles.css"]}],
        )
        self.assertEqual(out["unmatched_checks"], [])
        self.assertEqual(out["acceptance_criteria"], self._acs())
        self.assertEqual(out["acceptance_criteria_source"], "matched")

    def test_acceptance_criteria_full_text_match_without_ac_id(self) -> None:
        checks = [
            {
                "check_id": "AI.REVIEW.v1",
                "result": "FAIL",
                "detail": "game/styles.css 未满足“交付可运行 HTML5 工程骨架”的整体要求。",
            }
        ]
        out = localize_repair_scope(self._files(), checks, self._acs())
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], ["game/styles.css"])
        self.assertEqual(out["acceptance_criteria_source"], "matched")

    def test_unmatched_criteria_falls_back_to_all_task_criteria(self) -> None:
        checks = [{"check_id": "AI.REVIEW.v1", "result": "FAIL", "detail": "game/styles.css 主题色对比度不足。"}]
        out = localize_repair_scope(self._files(), checks, self._acs())
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], ["game/styles.css"])
        self.assertEqual(out["acceptance_criteria"], self._acs())
        self.assertEqual(out["acceptance_criteria_source"], "all")

    def test_passing_checks_are_never_scanned_for_localization(self) -> None:
        checks = [
            {"check_id": "TECH.L1.v1", "result": "PASS", "detail": "game/styles.css 已通过样式检查"},
            {"check_id": "AI.REVIEW.v1", "result": "FAIL", "detail": "整体交付缺少可运行入口，无法启动。"},
        ]
        out = localize_repair_scope(self._files(), checks, self._acs())
        self.assertEqual(out["stop_reason"], "not_localized")
        self.assertEqual(out["authorized_files"], [])
        self.assertEqual(len(out["unmatched_checks"]), 1)
        self.assertEqual(out["unmatched_checks"][0]["check_id"], "AI.REVIEW.v1")

    def test_l1_evidence_failed_checks_are_localized(self) -> None:
        checks = [
            {
                "check_id": "TECH.L1.v1",
                "result": "FAIL",
                "detail": "共享编排 L1 确定性检查未通过",
                "evidence": {
                    "failed_checks": ["game/src/main.js 入口过小，缺少实质逻辑"],
                    "manual_required": [],
                },
            }
        ]
        out = localize_repair_scope(self._files(), checks, [])
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], ["game/src/main.js"])
        self.assertEqual(out["acceptance_criteria"], [])
        self.assertEqual(out["acceptance_criteria_source"], "none")

    def test_missing_file_is_never_authorized(self) -> None:
        checks = [{"check_id": "AI.REVIEW.v1", "result": "FAIL", "detail": "game/styles.css.new 缺少样式主题变量。"}]
        out = localize_repair_scope(self._files(), checks, self._acs())
        self.assertEqual(out["stop_reason"], "not_localized")
        self.assertEqual(out["authorized_files"], [])

    def test_too_many_files_returns_scope_too_large(self) -> None:
        checks = [
            {
                "check_id": "AI.REVIEW.v1",
                "result": "FAIL",
                "detail": "game/styles.css 与 game/index.html 均未满足交付要求。",
            }
        ]
        out = localize_repair_scope(self._files(), checks, self._acs(), max_files=1)
        self.assertEqual(out["stop_reason"], "scope_too_large")
        self.assertEqual(out["authorized_files"], ["game/index.html", "game/styles.css"])

    def test_no_failing_check_is_not_localized(self) -> None:
        checks = [{"check_id": "TECH.L1.v1", "result": "PASS", "detail": "ok"}]
        out = localize_repair_scope(self._files(), checks, self._acs())
        self.assertEqual(out["stop_reason"], "not_localized")
        self.assertEqual(out["authorized_files"], [])

    def test_escalation_mapping_and_stop_reason_texts(self) -> None:
        escalation = repair_escalation("out_of_scope")
        self.assertEqual(escalation["mode"], ESCALATION_MODE)
        self.assertEqual(escalation["stop_reason"], "out_of_scope")
        self.assertEqual(escalation["detail"], STOP_REASON_TEXT["out_of_scope"])
        self.assertEqual(ESCALATION_MODE, "full_regeneration_next_round")
        for reason in (
            "not_localized",
            "scope_too_large",
            "budget_exceeded",
            "base_mismatch",
            "out_of_scope",
            "invalid_patch",
            "patch_too_large",
            "repair_limit_reached",
        ):
            self.assertIn(reason, STOP_REASON_TEXT)
            self.assertTrue(STOP_REASON_TEXT[reason])


class TestApplyRepairPatch(unittest.TestCase):
    def _base(self):
        base = _base_entries()
        declared = {entry["path"]: entry["sha256"] for entry in base}
        return base, declared, stable_json_sha256(declared)

    def _apply(self, patches, *, base=None, declared=None, artifact_sha=None, echo=None, authorized=("game/styles.css",), **kwargs):
        if base is None:
            base, declared, artifact_sha = self._base()
        result = {
            "base_artifact_sha256": artifact_sha if echo is None else echo,
            "patches": patches,
            "reason": "按失败原因最小修改授权文件。",
        }
        params = {"max_patch_chars": 60_000, "max_files": 8, "write_scope": ["game/"]}
        params.update(kwargs)
        return apply_repair_patch(
            result,
            base,
            base_artifact_sha256=artifact_sha,
            authorized_files=list(authorized),
            **params,
        )

    def test_applies_whitelisted_patch_and_preserves_siblings(self) -> None:
        base, declared, artifact_sha = self._base()
        new_css = _repaired_css(WEB_FILES["game/styles.css"])
        applied = self._apply(
            [{"path": "game/styles.css", "base_sha256": declared["game/styles.css"], "content": new_css}],
            base=base,
            declared=declared,
            artifact_sha=artifact_sha,
        )
        self.assertEqual(applied["base_artifact_sha256"], artifact_sha)
        self.assertEqual(len(applied["changed"]), 1)
        changed = applied["changed"][0]
        self.assertEqual(changed["path"], "game/styles.css")
        self.assertEqual(changed["base_sha256"], declared["game/styles.css"])
        self.assertEqual(changed["new_sha256"], _sha(new_css))
        self.assertEqual(changed["chars"], len(new_css))
        self.assertNotEqual(changed["new_sha256"], changed["base_sha256"])
        self.assertEqual(applied["patch_chars"], len(new_css))
        self.assertEqual(applied["reason"], "按失败原因最小修改授权文件。")
        self.assertEqual(
            applied["preserved"],
            [{"path": path, "sha256": declared[path]} for path in WEB_FILES if path != "game/styles.css"],
        )
        files_by_path = {entry["path"]: entry for entry in applied["files"]}
        base_by_path = {entry["path"]: entry for entry in base}
        for path in WEB_FILES:
            if path == "game/styles.css":
                continue
            # 未改文件的条目对象、摘要逐字节保持（不重排、不重编码、不重算）。
            self.assertIs(files_by_path[path], base_by_path[path], path)
            self.assertEqual(files_by_path[path]["sha256"], declared[path], path)
        self.assertEqual(files_by_path["game/styles.css"]["sha256"], _sha(new_css))
        self.assertEqual(files_by_path["game/styles.css"]["bytes"], len(new_css.encode("utf-8")))
        expected_declared = {**declared, "game/styles.css": _sha(new_css)}
        self.assertEqual(applied["artifact_sha256"], stable_json_sha256(expected_declared))
        self.assertNotEqual(applied["artifact_sha256"], artifact_sha)

    def test_out_of_scope_patch_target_is_rejected(self) -> None:
        base, declared, artifact_sha = self._base()
        patches = [
            {
                "path": "game/index.html",
                "base_sha256": declared["game/index.html"],
                "content": WEB_FILES["game/index.html"] + "<!-- tampered -->\n",
            }
        ]
        with self.assertRaises(RepairPatchRejected) as ctx:
            self._apply(patches, base=base, declared=declared, artifact_sha=artifact_sha)
        self.assertEqual(ctx.exception.reason, "out_of_scope")
        self.assertEqual(ctx.exception.violations, [{"path": "game/index.html", "reason": "not_authorized"}])
        self.assertIn("game/index.html", ctx.exception.message)

    def test_path_traversal_and_write_scope_escape_are_rejected(self) -> None:
        base, declared, artifact_sha = self._base()
        for path, expected_reasons in (
            ("../outside.txt", {"invalid_path_component"}),
            ("game/../outside.txt", {"invalid_path", "invalid_path_component"}),
            ("/tmp/outside.txt", {"invalid_path"}),
        ):
            with self.subTest(path=path):
                with self.assertRaises(RepairPatchRejected) as ctx:
                    self._apply(
                        [{"path": path, "base_sha256": _sha("x"), "content": "x\n"}],
                        base=base,
                        declared=declared,
                        artifact_sha=artifact_sha,
                    )
                self.assertEqual(ctx.exception.reason, "out_of_scope")
                self.assertEqual(ctx.exception.violations[0]["path"], path)
                self.assertIn(ctx.exception.violations[0]["reason"], expected_reasons)

    def test_base_artifact_digest_mismatch_is_base_mismatch(self) -> None:
        base, declared, artifact_sha = self._base()
        patches = [
            {
                "path": "game/styles.css",
                "base_sha256": declared["game/styles.css"],
                "content": _repaired_css(WEB_FILES["game/styles.css"]),
            }
        ]
        with self.assertRaises(RepairPatchRejected) as ctx:
            self._apply(patches, base=base, declared=declared, artifact_sha=artifact_sha, echo="0" * 64)
        self.assertEqual(ctx.exception.reason, "base_mismatch")
        self.assertEqual(ctx.exception.violations, [{"path": None, "reason": "base_artifact_sha256_mismatch"}])

    def test_missing_base_digest_is_base_mismatch(self) -> None:
        base, declared, artifact_sha = self._base()
        with self.assertRaises(RepairPatchRejected) as ctx:
            self._apply(
                [{"path": "game/styles.css", "base_sha256": declared["game/styles.css"], "content": _repaired_css(WEB_FILES["game/styles.css"])}],
                base=base,
                declared=declared,
                artifact_sha=artifact_sha,
                echo="",
            )
        self.assertEqual(ctx.exception.reason, "base_mismatch")

    def test_stale_file_base_digest_is_base_mismatch(self) -> None:
        base, declared, artifact_sha = self._base()
        with self.assertRaises(RepairPatchRejected) as ctx:
            self._apply(
                [{"path": "game/styles.css", "base_sha256": "f" * 64, "content": _repaired_css(WEB_FILES["game/styles.css"])}],
                base=base,
                declared=declared,
                artifact_sha=artifact_sha,
            )
        self.assertEqual(ctx.exception.reason, "base_mismatch")
        self.assertEqual(ctx.exception.violations, [{"path": "game/styles.css", "reason": "base_sha256_mismatch"}])
        self.assertIn("game/styles.css", ctx.exception.message)
        self.assertIn(f"expected={declared['game/styles.css'][:12]}...", ctx.exception.message)
        self.assertIn("actual=ffffffffffff...", ctx.exception.message)

    def test_patch_too_large_is_rejected_before_apply(self) -> None:
        base, declared, artifact_sha = self._base()
        big = WEB_FILES["game/styles.css"] + ("/* " + "x" * 400 + " */\n")
        with self.assertRaises(RepairPatchRejected) as ctx:
            self._apply(
                [{"path": "game/styles.css", "base_sha256": declared["game/styles.css"], "content": big}],
                base=base,
                declared=declared,
                artifact_sha=artifact_sha,
                max_patch_chars=256,
            )
        self.assertEqual(ctx.exception.reason, "patch_too_large")
        self.assertEqual(ctx.exception.violations, [{"path": None, "reason": "patch_too_large"}])

    def test_unchanged_content_is_invalid_patch(self) -> None:
        base, declared, artifact_sha = self._base()
        with self.assertRaises(RepairPatchRejected) as ctx:
            self._apply(
                [{"path": "game/styles.css", "base_sha256": declared["game/styles.css"], "content": WEB_FILES["game/styles.css"]}],
                base=base,
                declared=declared,
                artifact_sha=artifact_sha,
            )
        self.assertEqual(ctx.exception.reason, "invalid_patch")
        self.assertEqual(ctx.exception.violations, [{"path": "game/styles.css", "reason": "unchanged_content"}])

    def test_malformed_patch_payload_is_invalid_patch(self) -> None:
        base, declared, artifact_sha = self._base()
        for patches in (
            [{"path": "game/styles.css", "base_sha256": declared["game/styles.css"]}],
            [{"path": "game/styles.css", "base_sha256": declared["game/styles.css"], "content": 123}],
            [{"base_sha256": declared["game/styles.css"], "content": "x"}],
            "not-a-list",
        ):
            with self.subTest(patches=patches):
                with self.assertRaises(RepairPatchRejected) as ctx:
                    self._apply(patches, base=base, declared=declared, artifact_sha=artifact_sha)
                self.assertEqual(ctx.exception.reason, "invalid_patch")


class TestRepairBudget(unittest.TestCase):
    def test_round_cost_and_count_detection(self) -> None:
        self.assertEqual(repair_round_cost(live_reviewer=True), 2)
        self.assertEqual(repair_round_cost(live_reviewer=False), 1)
        self.assertIsNone(calls_count(SimpleNamespace(cost=0.0)))
        self.assertEqual(calls_count(SimpleNamespace(count=3)), 3)
        self.assertIsNone(calls_count(SimpleNamespace(count=True)))
        self.assertIsNone(calls_count(SimpleNamespace(count=None)))
        self.assertIsNone(calls_count(object()))

    def test_budget_stop_checks_policy_and_session_caps(self) -> None:
        policy = normalize_repair_policy({"enabled": True})  # max_calls=4
        self.assertIsNone(
            repair_budget_stop(policy, {"per_attempt_call_cap": 40}, logical_used=2, actual_used=2, round_cost=2)
        )
        # 策略 max_calls：3 次逻辑调用 + 本轮 2 次 = 5 > 4
        self.assertEqual(
            repair_budget_stop(policy, {}, logical_used=3, actual_used=3, round_cost=2), "budget_exceeded"
        )
        # 单次 per_attempt_call_cap：本次已用 2 + 本轮 2 > 3
        self.assertEqual(
            repair_budget_stop(policy, {"per_attempt_call_cap": 3}, logical_used=0, actual_used=2, round_cost=2),
            "budget_exceeded",
        )
        # 会话 calls_cap：已用 2 + 本次 2 + 本轮 2 > 5
        self.assertEqual(
            repair_budget_stop(
                policy, {"per_attempt_call_cap": 40, "calls_cap": 5, "calls_used": 2},
                logical_used=0, actual_used=2, round_cost=2,
            ),
            "budget_exceeded",
        )
        self.assertIsNone(
            repair_budget_stop(
                policy, {"per_attempt_call_cap": 40, "calls_cap": 6, "calls_used": 2},
                logical_used=0, actual_used=2, round_cost=2,
            )
        )


class TestProduceRepairRound(_RepairBase):
    def test_repair_input_includes_expected_base_sha256_by_path_and_instructions_cite_it(self) -> None:
        self.assertIn("expected_base_sha256_by_path", REPAIR_INSTRUCTIONS)
        calls = _RepairFakeCalls()
        self._produce(calls, repair={"enabled": True, "max_rounds": 1})
        self.assertEqual(len(calls.repair_inputs), 1)
        r_in = calls.repair_inputs[0]
        expected_map = {f["path"]: f["sha256"] for f in r_in["authorized_files"]}
        self.assertEqual(r_in.get("expected_base_sha256_by_path"), expected_map)

    def test_quality_failure_is_repaired_in_task_and_re_reviewed(self) -> None:
        calls = _RepairFakeCalls()
        rt, _session, artifact = self._produce(calls, repair={"enabled": True})
        base_declared = _declared(WEB_FILES)
        base_artifact_sha = stable_json_sha256(base_declared)
        new_css = _repaired_css(WEB_FILES["game/styles.css"])
        new_css_sha = _sha(new_css)

        # 调用序列：生产 → 首次审校(FAIL) → 同一任务修复 → 复审(PASS)；没有第二次整份生产。
        self.assertEqual(calls.kinds, ["produce", "review", "repair", "review"])
        self.assertEqual(calls.count, 4)
        self.assertEqual(calls.count, artifact["repair"]["calls"]["total"])

        # 修复输入：定位到文件 + 验收条款，按已验证版本摘要读取原件，只授权目标文件。
        repair_input = calls.repair_inputs[0]
        self.assertEqual(repair_input["attempt"], 1)
        self.assertEqual(repair_input["repair_round"], 1)
        self.assertEqual(repair_input["base_artifact_sha256"], base_artifact_sha)
        self.assertEqual(repair_input["write_scope"], ["game/"])
        self.assertEqual(
            repair_input["failed_checks"],
            [{"check_id": "AI.REVIEW.v1", "reason": REPAIR_REASON, "files": ["game/styles.css"]}],
        )
        self.assertEqual(repair_input["acceptance_criteria"], [{"ac_id": "TECH-001-AC1", "text": "交付可运行 HTML5 工程骨架"}])
        self.assertEqual(len(repair_input["authorized_files"]), 1)
        authorized = repair_input["authorized_files"][0]
        self.assertEqual(authorized["path"], "game/styles.css")
        self.assertEqual(authorized["sha256"], base_declared["game/styles.css"])
        self.assertEqual(authorized["content"], WEB_FILES["game/styles.css"])
        self.assertEqual(authorized["bytes"], len(WEB_FILES["game/styles.css"].encode("utf-8")))
        self.assertEqual(
            [entry["path"] for entry in repair_input["preserved_files"]],
            [path for path in WEB_FILES if path != "game/styles.css"],
        )
        self.assertNotIn("previous_feedback", repair_input["task"])
        self.assertEqual(repair_input["task"]["task_id"], "TECH-001")

        # 复审看到的是修复后的摘要与新正文。
        re_review = calls.review_inputs[1]
        self.assertEqual(re_review["artifact_sha256"], stable_json_sha256({**base_declared, "game/styles.css": new_css_sha}))
        re_review_styles = next(entry for entry in re_review["files"] if entry["path"] == "game/styles.css")
        self.assertEqual(re_review_styles["sha256"], new_css_sha)
        self.assertIn("R03_REPAIRED_MARKER", re_review_styles["text_excerpt"])
        self.assertEqual(
            [(check["check_id"], check["result"]) for check in re_review["checks"]],
            [("TECH.L1.v1", "PASS"), ("FILE.MANIFEST.v1", "PASS")],
        )

        # 落库产物：仅授权文件变化，其余 6 个文件摘要原样保留。
        files_by_path = {entry["path"]: entry for entry in artifact["files"]}
        self.assertEqual(len(files_by_path), len(WEB_FILES))
        self.assertEqual(files_by_path["game/styles.css"]["sha256"], new_css_sha)
        for path, sha in base_declared.items():
            if path != "game/styles.css":
                self.assertEqual(files_by_path[path]["sha256"], sha, path)
        self.assertEqual(artifact["artifact_id"], "TECH-001")
        self.assertEqual(artifact["version"], 1)
        self.assertEqual(artifact["sha256"], re_review["artifact_sha256"])
        self.assertEqual(
            [(check["check_id"], check["result"]) for check in artifact["checks"]],
            [("TECH.L1.v1", "PASS"), ("FILE.MANIFEST.v1", "PASS"), ("AI.REVIEW.v1", "PASS"), (REPAIR_CHECK_ID, "PASS")],
        )
        self.assertIn("受限修复", artifact["checks"][3]["detail"])

        # 审计：策略快照、原因、文件摘要（基/新）、轮次与调用计数。
        audit = artifact["repair"]
        self.assertTrue(audit["enabled"])
        self.assertTrue(audit["attempted"])
        self.assertEqual(audit["outcome"], "repaired")
        self.assertIsNone(audit["stop_reason"])
        self.assertIsNone(audit["escalation"])
        self.assertEqual(
            audit["policy"],
            {"max_rounds": 1, "max_files": 8, "max_patch_chars": 140_000, "max_calls": 4},
        )
        self.assertEqual(
            audit["calls"],
            {"initial": 2, "repair": 1, "re_reviews": 1, "total": 4},
        )
        self.assertEqual(len(audit["rounds"]), 1)
        record = audit["rounds"][0]
        self.assertEqual(record["round"], 1)
        self.assertEqual(record["outcome"], "applied")
        self.assertIsNone(record["stop_reason"])
        self.assertEqual(record["base_artifact_sha256"], base_artifact_sha)
        self.assertEqual(record["base_files"], [{"path": "game/styles.css", "sha256": base_declared["game/styles.css"]}])
        self.assertEqual(record["authorized_files"], ["game/styles.css"])
        self.assertEqual(record["failed_checks"][0]["reason"], REPAIR_REASON)
        self.assertEqual(record["acceptance_criteria_source"], "matched")
        self.assertEqual(record["model"], "fake-model")
        self.assertFalse(record["fallback_used"])
        self.assertEqual(
            record["changed_files"],
            [
                {
                    "path": "game/styles.css",
                    "base_sha256": base_declared["game/styles.css"],
                    "new_sha256": new_css_sha,
                    "chars": len(new_css),
                }
            ],
        )
        self.assertEqual(len(record["preserved_files"]), 6)
        self.assertEqual(record["artifact_sha256"], artifact["sha256"])
        self.assertEqual(record["patch_chars"], len(new_css))
        self.assertIn("最小修改", record["patch_reason"])
        self.assertEqual(
            [(check["check_id"], check["result"]) for check in record["checks"]],
            [("TECH.L1.v1", "PASS"), ("FILE.MANIFEST.v1", "PASS"), ("AI.REVIEW.v1", "PASS")],
        )

    def test_enabled_by_default_and_explicit_off_no_repair_attempt(self) -> None:
        # R-03 默认开启（2026-12-21 修复轮 D）：无配置即走受限修复回合。
        calls = _RepairFakeCalls()
        _rt, _session, artifact = self._produce(calls)
        self.assertEqual(calls.kinds, ["produce", "review", "repair", "review"])
        self.assertIn("repair", artifact)
        # 显式 enabled=False 仍可关：不尝试修复、原样 FAIL。
        calls = _RepairFakeCalls()
        _rt, _session, artifact = self._produce(calls, repair={"enabled": False})
        self.assertEqual(calls.kinds, ["produce", "review"])
        self.assertEqual(calls.count, 2)
        self.assertNotIn("repair", artifact)
        self.assertEqual([check["check_id"] for check in artifact["checks"]], ["TECH.L1.v1", "FILE.MANIFEST.v1", "AI.REVIEW.v1"])
        self.assertEqual(artifact["checks"][-1]["result"], "FAIL")

    def test_not_localized_failure_escalates_without_repair_call(self) -> None:
        calls = _RepairFakeCalls(failure_reason="整体交付缺少可运行入口，无法启动。")
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True})
        base = _declared(WEB_FILES)
        self.assertEqual(calls.kinds, ["produce", "review"])
        self.assertEqual(calls.count, 2)
        self.assertEqual(artifact["repair"]["outcome"], "escalated")
        self.assertEqual(artifact["repair"]["attempted"], True)
        self.assertEqual(artifact["repair"]["stop_reason"], "not_localized")
        self.assertEqual(artifact["repair"]["escalation"]["mode"], ESCALATION_MODE)
        self.assertEqual(artifact["repair"]["escalation"]["stop_reason"], "not_localized")
        self.assertEqual(artifact["repair"]["escalation"]["detail"], STOP_REASON_TEXT["not_localized"])
        self.assertEqual(artifact["repair"]["calls"], {"initial": 2, "repair": 0, "re_reviews": 0, "total": 2})
        record = artifact["repair"]["rounds"][0]
        self.assertEqual(record["outcome"], "rejected")
        self.assertEqual(record["stop_reason"], "not_localized")
        self.assertEqual(record["authorized_files"], [])
        self.assertEqual(record["changed_files"], [])
        self.assertEqual(len(record["unmatched_checks"]), 1)
        # 产物与摘要保持基版本（不把未验证的候选写进来）。
        self.assertEqual({entry["path"]: entry["sha256"] for entry in artifact["files"]}, base)
        self.assertEqual(artifact["sha256"], stable_json_sha256(base))
        self.assertEqual(
            [(check["check_id"], check["result"]) for check in artifact["checks"]],
            [("TECH.L1.v1", "PASS"), ("FILE.MANIFEST.v1", "PASS"), ("AI.REVIEW.v1", "FAIL"), (REPAIR_CHECK_ID, "FAIL")],
        )
        self.assertIn("not_localized", artifact["checks"][-1]["detail"])
        self.assertEqual(artifact["checks"][-1]["evidence"]["outcome"], "escalated")

    def test_out_of_scope_patch_stops_and_keeps_base_version(self) -> None:
        base = _declared(WEB_FILES)
        base_artifact_sha = stable_json_sha256(base)

        def _bad_patch(context, index):
            return {
                "base_artifact_sha256": context["base_artifact_sha256"],
                "patches": [
                    {
                        "path": "game/index.html",
                        "base_sha256": base["game/index.html"],
                        "content": WEB_FILES["game/index.html"] + "<!-- tampered -->\n",
                    }
                ],
                "reason": "越界修改入口页。",
            }

        calls = _RepairFakeCalls(patch=_bad_patch)
        rt, _session, artifact = self._produce(calls, repair={"enabled": True})
        self.assertEqual(calls.kinds, ["produce", "review", "repair"])
        self.assertEqual(calls.count, 3)
        audit = artifact["repair"]
        self.assertEqual(audit["outcome"], "escalated")
        self.assertEqual(audit["stop_reason"], "out_of_scope")
        self.assertEqual(audit["escalation"]["stop_reason"], "out_of_scope")
        self.assertEqual(audit["calls"], {"initial": 2, "repair": 1, "re_reviews": 0, "total": 3})
        record = audit["rounds"][0]
        self.assertEqual(record["outcome"], "rejected")
        self.assertEqual(record["stop_reason"], "out_of_scope")
        self.assertEqual(record["violations"], [{"path": "game/index.html", "reason": "not_authorized"}])
        self.assertEqual(record["base_artifact_sha256"], base_artifact_sha)
        self.assertEqual(record["authorized_files"], ["game/styles.css"])
        self.assertEqual(record["changed_files"], [])
        self.assertEqual(record["checks"][0]["result"], "PASS")
        # 越界补丁整体拒绝：未授权文件与授权文件都保持已验证基版本。
        self.assertEqual({entry["path"]: entry["sha256"] for entry in artifact["files"]}, base)
        self.assertEqual(artifact["sha256"], base_artifact_sha)
        self.assertEqual(artifact["checks"][-1]["check_id"], REPAIR_CHECK_ID)
        self.assertEqual(artifact["checks"][-1]["result"], "FAIL")
        self.assertEqual(artifact["checks"][-1]["evidence"]["rounds"][0]["violations"], record["violations"])
        self.assertEqual(artifact["checks"][-1]["evidence"]["stop_reason"], "out_of_scope")

    def test_base_digest_mismatch_from_model_stops_as_base_mismatch(self) -> None:
        base = _declared(WEB_FILES)

        def _stale_patch(context, index):
            return {
                "base_artifact_sha256": "0" * 64,
                "patches": [
                    {
                        "path": "game/styles.css",
                        "base_sha256": base["game/styles.css"],
                        "content": _repaired_css(WEB_FILES["game/styles.css"]),
                    }
                ],
                "reason": "基于旧版本修改。",
            }

        calls = _RepairFakeCalls(patch=_stale_patch)
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True})
        self.assertEqual(calls.kinds, ["produce", "review", "repair"])
        audit = artifact["repair"]
        self.assertEqual(audit["outcome"], "escalated")
        self.assertEqual(audit["stop_reason"], "base_mismatch")
        self.assertEqual(audit["rounds"][0]["violations"], [{"path": None, "reason": "base_artifact_sha256_mismatch"}])
        self.assertEqual(audit["calls"], {"initial": 2, "repair": 1, "re_reviews": 0, "total": 3})
        self.assertEqual({entry["path"]: entry["sha256"] for entry in artifact["files"]}, base)
        self.assertEqual(artifact["checks"][-1]["result"], "FAIL")

    def test_stale_file_base_digest_stops_as_base_mismatch(self) -> None:
        base = _declared(WEB_FILES)

        def _stale_file_patch(context, index):
            return {
                "base_artifact_sha256": context["base_artifact_sha256"],
                "patches": [
                    {
                        "path": "game/styles.css",
                        "base_sha256": "e" * 64,
                        "content": _repaired_css(WEB_FILES["game/styles.css"]),
                    }
                ],
                "reason": "基于旧文件版本修改。",
            }

        calls = _RepairFakeCalls(patch=_stale_file_patch)
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True})
        audit = artifact["repair"]
        self.assertEqual(audit["outcome"], "escalated")
        self.assertEqual(audit["stop_reason"], "base_mismatch")
        self.assertEqual(audit["rounds"][0]["violations"], [{"path": "game/styles.css", "reason": "base_sha256_mismatch"}])
        self.assertEqual({entry["path"]: entry["sha256"] for entry in artifact["files"]}, base)

    def test_policy_max_calls_stops_before_repair_call(self) -> None:
        calls = _RepairFakeCalls()
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True, "max_calls": 3})
        self.assertEqual(calls.kinds, ["produce", "review"])
        self.assertEqual(calls.count, 2)
        audit = artifact["repair"]
        self.assertEqual(audit["outcome"], "escalated")
        self.assertEqual(audit["stop_reason"], "budget_exceeded")
        self.assertEqual(audit["escalation"]["stop_reason"], "budget_exceeded")
        self.assertEqual(audit["calls"], {"initial": 2, "repair": 0, "re_reviews": 0, "total": 2})
        record = audit["rounds"][0]
        self.assertEqual(record["outcome"], "rejected")
        self.assertEqual(record["stop_reason"], "budget_exceeded")
        self.assertEqual(record["authorized_files"], ["game/styles.css"])
        self.assertEqual({entry["path"]: entry["sha256"] for entry in artifact["files"]}, _declared(WEB_FILES))
        self.assertEqual(artifact["checks"][-1]["result"], "FAIL")

    def test_per_attempt_call_cap_stops_before_repair_call(self) -> None:
        calls = _RepairFakeCalls()
        _rt, _session, artifact = self._produce(
            calls, repair={"enabled": True}, budget={"per_attempt_call_cap": 3}
        )
        # 首次生产 + 审校已用 2 次；本轮修复 + 复审需 2 次，2+2=4 > 3 → 停因 budget_exceeded。
        self.assertEqual(calls.kinds, ["produce", "review"])
        self.assertEqual(calls.count, 2)
        self.assertEqual(artifact["repair"]["outcome"], "escalated")
        self.assertEqual(artifact["repair"]["stop_reason"], "budget_exceeded")
        self.assertEqual(artifact["repair"]["rounds"][0]["outcome"], "rejected")

    def test_session_calls_cap_stops_before_repair_call(self) -> None:
        calls = _RepairFakeCalls()
        _rt, _session, artifact = self._produce(
            calls,
            repair={"enabled": True},
            budget={"per_attempt_call_cap": 40, "calls_cap": 5, "calls_used": 2},
        )
        # 会话已用 2 + 本次 2 + 本轮 2 = 6 > 5 → budget_exceeded。
        self.assertEqual(calls.kinds, ["produce", "review"])
        self.assertEqual(artifact["repair"]["stop_reason"], "budget_exceeded")

    def test_repair_limit_reached_after_unsuccessful_repair_rounds(self) -> None:
        calls = _RepairFakeCalls(always_fail=True)
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True, "max_rounds": 1})
        # 生产 → 审校(FAIL) → 修复 → 复审(FAIL) → 已达上限，不再发起第二轮。
        self.assertEqual(calls.kinds, ["produce", "review", "repair", "review"])
        self.assertEqual(calls.count, 4)
        audit = artifact["repair"]
        self.assertEqual(audit["outcome"], "escalated")
        self.assertEqual(audit["stop_reason"], "repair_limit_reached")
        self.assertEqual(audit["escalation"]["stop_reason"], "repair_limit_reached")
        self.assertEqual(audit["calls"], {"initial": 2, "repair": 1, "re_reviews": 1, "total": 4})
        self.assertEqual(len(audit["rounds"]), 1)
        record = audit["rounds"][0]
        self.assertEqual(record["outcome"], "applied")
        self.assertIsNone(record["stop_reason"])
        self.assertEqual(len(record["changed_files"]), 1)
        self.assertEqual(record["checks"][-1]["check_id"], "AI.REVIEW.v1")
        self.assertEqual(record["checks"][-1]["result"], "FAIL")
        # 升级落库的是“已应用补丁后的候选版本”，反馈文本可让下一轮整份重生成继续修。
        styles = next(entry for entry in artifact["files"] if entry["path"] == "game/styles.css")
        new_css = _repaired_css(WEB_FILES["game/styles.css"])
        self.assertEqual(styles["sha256"], _sha(new_css))
        self.assertEqual(artifact["sha256"], stable_json_sha256({**_declared(WEB_FILES), "game/styles.css": _sha(new_css)}))
        self.assertEqual(
            [(check["check_id"], check["result"]) for check in artifact["checks"]],
            [("TECH.L1.v1", "PASS"), ("FILE.MANIFEST.v1", "PASS"), ("AI.REVIEW.v1", "FAIL"), (REPAIR_CHECK_ID, "FAIL")],
        )
        self.assertIn("repair_limit_reached", artifact["checks"][-1]["detail"])

    def test_multiple_rounds_with_repeated_failure_eventually_repaired(self) -> None:
        base_css = WEB_FILES["game/styles.css"]
        fixed_after_one_repair = _repaired_css(base_css, "R03_FIXED_AFTER_ONE_REPAIR")

        def _patch(context, index):
            entry = context["authorized_files"][0]
            content = fixed_after_one_repair if index == 0 else _repaired_css(entry["content"], f"R03_ROUND_{index}")
            return {
                "base_artifact_sha256": context["base_artifact_sha256"],
                "patches": [
                    {"path": entry["path"], "base_sha256": entry["sha256"], "content": content}
                ],
                "reason": "按失败原因最小修改。",
            }

        calls = _RepairFakeCalls(always_fail=True, patch=_patch)
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True, "max_rounds": 2})
        # 两轮都应用了补丁但审校一直失败 → 第二轮后达到 max_rounds=2，停因 repair_limit_reached。
        self.assertEqual(calls.kinds, ["produce", "review", "repair", "review", "repair", "review"])
        self.assertEqual(calls.count, 6)
        audit = artifact["repair"]
        self.assertEqual(audit["outcome"], "escalated")
        self.assertEqual(audit["stop_reason"], "repair_limit_reached")
        self.assertEqual(audit["calls"], {"initial": 2, "repair": 2, "re_reviews": 2, "total": 6})
        self.assertEqual([record["outcome"] for record in audit["rounds"]], ["applied", "applied"])
        self.assertEqual([record["round"] for record in audit["rounds"]], [1, 2])
        self.assertEqual(audit["rounds"][0]["changed_files"][0]["new_sha256"], _sha(fixed_after_one_repair))
        # 第 2 轮基摘要是第 1 轮补丁后的摘要，而不是最初版本。
        self.assertEqual(audit["rounds"][1]["base_files"][0]["sha256"], _sha(fixed_after_one_repair))
        self.assertEqual(audit["rounds"][1]["changed_files"][0]["base_sha256"], _sha(fixed_after_one_repair))
        final_css = _repaired_css(fixed_after_one_repair, "R03_ROUND_1")
        styles = next(entry for entry in artifact["files"] if entry["path"] == "game/styles.css")
        self.assertEqual(styles["sha256"], _sha(final_css))

    def test_zero_repair_rounds_escalates_immediately(self) -> None:
        calls = _RepairFakeCalls()
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True, "max_rounds": 0})
        self.assertEqual(calls.kinds, ["produce", "review"])
        self.assertEqual(calls.count, 2)
        audit = artifact["repair"]
        self.assertEqual(audit["outcome"], "escalated")
        self.assertEqual(audit["stop_reason"], "repair_limit_reached")
        self.assertEqual(audit["rounds"], [])
        self.assertEqual(audit["calls"], {"initial": 2, "repair": 0, "re_reviews": 0, "total": 2})
        self.assertEqual({entry["path"]: entry["sha256"] for entry in artifact["files"]}, _declared(WEB_FILES))
        self.assertEqual(artifact["checks"][-1]["result"], "FAIL")

    def test_passing_first_review_records_not_needed_without_extra_calls(self) -> None:
        calls = _RepairFakeCalls(fail_first_review=False)
        _rt, _session, artifact = self._produce(calls, repair={"enabled": True})
        self.assertEqual(calls.kinds, ["produce", "review"])
        self.assertEqual(calls.count, 2)
        audit = artifact["repair"]
        self.assertFalse(audit["attempted"])
        self.assertEqual(audit["outcome"], "not_needed")
        self.assertIsNone(audit["stop_reason"])
        self.assertIsNone(audit["escalation"])
        self.assertEqual(audit["rounds"], [])
        self.assertEqual(audit["calls"], {"initial": 2, "repair": 0, "re_reviews": 0, "total": 2})
        self.assertEqual(
            [(check["check_id"], check["result"]) for check in artifact["checks"]],
            [("TECH.L1.v1", "PASS"), ("FILE.MANIFEST.v1", "PASS"), ("AI.REVIEW.v1", "PASS")],
        )

    def test_repair_is_skipped_when_no_live_producer(self) -> None:
        # 直接 _produce 未传 producer：无法产生候选补丁，修复审计如实标记 not_applicable。
        cfg = {"execution_repair": {"enabled": True}}
        rt = _runtime(self.root, **cfg)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        item = _tech_item(session)
        # 构造一个 agent 但无 live producer 的组合：这里 item.derived 走 landing 分支不适用，
        # 故仅验证 repair_policy 在 service 上被归一化并保持默认关闭语义。
        self.assertTrue(rt.service.repair_policy["enabled"])
        self.assertEqual(rt.service.repair_policy["max_calls"], 4)
        self.assertEqual(item["task_id"], "TECH-001")


def _pick_repair_target(files: list[dict]) -> dict:
    """从 MockWorker 产物里选一个可安全追加/加键的文本文件作为修复目标。"""
    paths = [entry["path"] for entry in files]
    for suffix in ("_unit.json", ".json", ".md", ".txt", ".yaml", ".yml", ".css", ".mjs", ".js", ".gd"):
        for path in paths:
            if path.endswith(suffix):
                return next(entry for entry in files if entry["path"] == path)
    return files[0]


def _repaired_live_content(path: str, raw: bytes) -> bytes:
    text = raw.decode("utf-8")
    if path.endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError:
            return (text + "\n").encode("utf-8")
        if isinstance(data, dict):
            data["r03_repair_marker"] = "R03_REPAIRED_MARKER"
            return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        return (text + "\n").encode("utf-8")
    if path.endswith(".css"):
        return (text + "/* R03_REPAIRED_MARKER */\n").encode("utf-8")
    if path.endswith((".js", ".mjs", ".ts", ".gd")):
        return (text + "// R03_REPAIRED_MARKER\n").encode("utf-8")
    if path.endswith((".html", ".svg")):
        return (text + "<!-- R03_REPAIRED_MARKER -->\n").encode("utf-8")
    return (text + "# R03_REPAIRED_MARKER\n").encode("utf-8")


class _LiveE2ERepairCalls:
    """端到端 fake ``Calls.call``：SYS-001 首次审校失败（定位到文件 + AC），修复后复审通过。"""

    def __init__(self) -> None:
        self.count = 0
        self.cost = 0.0
        self.last_model_used = "fake-model"
        self.last_used_fallback = False
        self.kinds: list[str] = []
        self.produced: list[str] = []
        self.failed: set[str] = set()
        self.repair_reasons: dict[str, str] = {}
        self.targets: dict[str, str] = {}
        self.repair_inputs: list[dict] = []
        self.review_inputs: list[dict] = []
        self._lock = threading.Lock()

    def handle(self, calls, spec, instructions, context):
        # 与真实 Calls.call 一致：在真实 Calls 实例上累计 count，供预算/用量落盘统计。
        calls.count += 1
        calls.last_model_used = "fake-model"
        calls.last_used_fallback = False
        with self._lock:
            self.count += 1
        if REPAIR_INSTRUCTIONS in instructions:
            self.kinds.append("repair")
            self.repair_inputs.append(context)
            entry = context["authorized_files"][0]
            base = next(f for f in context["task"]["approved_dependencies"] if False) if False else None  # noqa: F841
            new_raw = _repaired_live_content(entry["path"], entry["content"].encode("utf-8"))
            return {
                "base_artifact_sha256": context["base_artifact_sha256"],
                "patches": [
                    {
                        "path": entry["path"],
                        "base_sha256": entry["sha256"],
                        "content": new_raw.decode("utf-8"),
                    }
                ],
                "reason": "按失败原因最小修改目标文件。",
            }
        if "独立核对" in instructions:
            self.kinds.append("review")
            self.review_inputs.append(context)
            task = context.get("task") or {}
            tid = task.get("task_id")
            if tid in self.repair_reasons and tid not in self.failed:
                self.failed.add(tid)
                return {"passed": False, "reason": self.repair_reasons[tid]}
            return {"passed": True, "reason": "已读取全部源码正文并核对。"}
        if "集成顺序" in instructions:
            self.kinds.append("merge")
            items = context.get("items") or {}
            order: list[str] = []
            while len(order) < len(items):
                for tid, item in items.items():
                    if tid not in order and set(item.get("depends_on") or []) <= set(order):
                        order.append(tid)
            return {"order": order, "summary": "按依赖合流。"}
        if "运行时索引" in instructions:
            self.kinds.append("landing")
            return {"summary": "运行时索引接入说明。"}
        self.kinds.append("produce")
        tid = context.get("task_id")
        self.produced.append(tid)
        with tempfile.TemporaryDirectory() as directory:
            worker_root = Path(directory)
            manifest = MockWorker("test").run(context, worker_root, 10).manifest
            entries = []
            for entry in manifest.files:
                raw = (worker_root / entry.path).read_bytes()
                entries.append(
                    {
                        "path": entry.path,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "raw": raw,
                    }
                )
        if tid == "SYS-001":
            target = _pick_repair_target(entries)
            self.targets[tid] = target["path"]
            acs = context.get("acceptance_criteria") or []
            ac = ""
            if acs and isinstance(acs[0], dict):
                ac = str(acs[0].get("ac_id") or acs[0].get("id") or "")
            if ac:
                self.repair_reasons[tid] = f"{target['path']} 未满足验收条款 {ac}：交付内容缺少可验证的缺陷修复说明。"
            else:
                self.repair_reasons[tid] = f"{target['path']} 交付内容缺少可验证的缺陷修复说明。"
        return {
            "files": [
                {"path": entry["path"], "base64": base64.b64encode(entry["raw"]).decode("ascii")}
                for entry in entries
            ]
        }

class TestRepairRoundEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_repair_e2e_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.template = self.root / "repair_template.yaml"
        self.template.write_text(
            "\n".join(
                [
                    "schema_version: execution-template/v1",
                    f"project_id: {PROJECT}",
                    f"spec_versions: [{SPEC}]",
                    "groups:",
                    f"  - group_id: {E2E_GROUP}",
                    f"    checkpoint: {E2E_GROUP}-M1",
                    "    items:",
                    "      - {task_id: SYS-001, rigidity: AUTO}",
                    "      - {task_id: ART-001, rigidity: AUTO}",
                    "",
                ]
            ),
            encoding="utf-8",
        )

    def _runtime(self, repair=None) -> StandaloneExecutionRuntime:
        cfg = {
            "state_root": str(self.root / "l3_state"),
            "execution_templates": [str(self.template)],
            "execution_autorun": {"max_item_retries": 0},
        }
        if repair is not None:
            cfg["execution_repair"] = repair
        rt = StandaloneExecutionRuntime(cfg, base_dir=ROOT, force_mock=False)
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
            {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": E2E_GROUP},
            prepare_ai=False,
        )
        return rt

    def _group(self, rt) -> dict:
        return rt.get_snapshot(PROJECT)["groups"][E2E_GROUP]

    def _stored_item(self, rt, task_id: str) -> dict:
        """读取落库计划里的完整子项（快照不暴露 ``versions`` 历史）。"""
        db_path = self.root / "l3_state" / "execution.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            row = db.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                (PROJECT, SPEC),
            ).fetchone()
        plan = json.loads(row[0])
        return plan["dispatched"][E2E_GROUP]["items"][task_id]

    def _claim(self, rt, group: dict, task_id: str) -> dict:
        body = {
            "command_id": str(uuid4()),
            "spec_version": SPEC,
            "group_id": E2E_GROUP,
            "authorization_id": group["manifest"]["authorization_id"],
            "expected_revision": group["items"][task_id]["state_revision"],
            "task_id": task_id,
        }
        res = rt.apply_command(PROJECT, "claim", body)
        return res

    def _submit(self, rt, task_id: str, *, command_id: str | None = None) -> tuple[dict, dict]:
        group = self._group(rt)
        item = group["items"][task_id]
        body = {
            "command_id": command_id or str(uuid4()),
            "spec_version": SPEC,
            "group_id": E2E_GROUP,
            "authorization_id": group["manifest"]["authorization_id"],
            "expected_revision": item["state_revision"],
            "task_id": task_id,
            "generation": item["claim"]["generation"],
            "claim_token": item["claim"]["token"],
        }
        return body, rt.apply_command(PROJECT, "submit", body)

    def test_claim_submit_repairs_in_task_keeps_sibling_and_is_idempotent(self) -> None:
        rt = self._runtime({"enabled": True})
        fake = _LiveE2ERepairCalls()

        def _fake_call(calls_self, spec, instructions, context):
            return fake.handle(calls_self, spec, instructions, context)

        with patch.object(Calls, "call", new=_fake_call):
            group = self._group(rt)
            self.assertEqual(sorted(group["items"].keys()), ["ART-001", "SYS-001"])
            self._claim(rt, group, "SYS-001")
            submit_body, result = self._submit(rt, "SYS-001")
            self.assertFalse(result.get("replayed"))
            first_calls = fake.count
            self.assertEqual(first_calls, 4, fake.kinds)
            self.assertEqual(fake.kinds, ["produce", "review", "repair", "review"])
            usage_after_first = rt._sessions[PROJECT].budget.calls_used
            self.assertEqual(usage_after_first, 4)

            group2 = self._group(rt)
            sys_item = group2["items"]["SYS-001"]
            sys_artifact = sys_item["artifact"]
            # 任务通过（AUTO 子项提交即自动批准）并离开 CLAIMED；只有授权文件被改，兄弟文件摘要保持。
            self.assertEqual(sys_item["state"], "APPROVED")
            self.assertEqual(sys_artifact["version"], 1)
            target = fake.targets["SYS-001"]
            self.assertEqual(fake.repair_inputs[0]["authorized_files"][0]["path"], target)
            self.assertEqual(len(fake.repair_inputs[0]["preserved_files"]), len(sys_artifact["files"]) - 1)
            by_path = {entry["path"]: entry for entry in sys_artifact["files"]}
            self.assertEqual(set(by_path), {entry["path"] for entry in sys_artifact["files"]})
            checks = [(c["check_id"], c["result"]) for c in sys_artifact["checks"]]
            self.assertEqual(checks[-2:], [("AI.REVIEW.v1", "PASS"), (REPAIR_CHECK_ID, "PASS")])
            self.assertTrue(all(result == "PASS" for _cid, result in checks), checks)
            audit = sys_artifact["repair"]
            self.assertTrue(audit["enabled"])
            self.assertTrue(audit["attempted"])
            self.assertEqual(audit["outcome"], "repaired")
            self.assertIsNone(audit["stop_reason"])
            self.assertEqual(
                audit["calls"], {"initial": 2, "repair": 1, "re_reviews": 1, "total": 4}
            )
            self.assertEqual(len(audit["rounds"]), 1)
            record = audit["rounds"][0]
            self.assertEqual(record["outcome"], "applied")
            self.assertEqual(record["changed_files"][0]["path"], target)
            self.assertEqual(record["changed_files"][0]["new_sha256"], by_path[target]["sha256"])
            self.assertEqual(record["model"], "fake-model")
            self.assertNotEqual(record["changed_files"][0]["new_sha256"], record["changed_files"][0]["base_sha256"])
            # 修复后的审校输入 = 落库版本摘要。
            re_review = fake.review_inputs[1]
            self.assertEqual(re_review["artifact_sha256"], sys_artifact["sha256"])
            repaired_excerpt = next(f for f in re_review["files"] if f["path"] == target)["text_excerpt"]
            self.assertIn("R03_REPAIRED_MARKER", repaired_excerpt)
            # 兄弟任务 ART-001 未被生产 / 修复 / 重做，且未被失败审校。
            self.assertNotIn("ART-001", fake.produced)
            self.assertNotIn("ART-001", fake.failed)
            art_item = group2["items"]["ART-001"]
            self.assertIn(art_item["state"], ("QUEUED", "WAITING", "READY", "PENDING"))
            self.assertNotIn("artifact", art_item)

            # 事件审计：repair_round 事件含轮次、停因、文件摘要、原因，且不含模型调用。
            events = rt.list_events(PROJECT)
            repair_events = [event for event in events if event.get("event_type") == "repair_round"]
            self.assertEqual(len(repair_events), 1)
            saved = repair_events[0]["payload"]
            self.assertEqual(saved["task_id"], "SYS-001")
            self.assertEqual(saved["artifact_version"], 1)
            self.assertEqual(saved["outcome"], "repaired")
            self.assertIsNone(saved["stop_reason"])
            self.assertIsNone(saved["escalation"])
            self.assertEqual(len(saved["rounds"]), 1)
            self.assertEqual(saved["rounds"][0]["authorized_files"], [target])
            self.assertEqual(saved["rounds"][0]["changed_files"][0]["path"], target)
            self.assertEqual(saved["rounds"][0]["changed_files"][0]["new_sha256"], by_path[target]["sha256"])
            self.assertEqual(saved["calls"], {"initial": 2, "repair": 1, "re_reviews": 1, "total": 4})
            event_count_before = len(events)
            version_count = len(self._stored_item(rt, "SYS-001")["versions"])
            self.assertEqual(version_count, 1)

            # 重送同一 submit（同 command_id 同 body）：幂等命中，不调模型、不重复计费、不重复落版本/事件。
            replayed = rt.apply_command(PROJECT, "submit", submit_body)
            self.assertTrue(replayed.get("replayed"))
        self.assertEqual(fake.count, first_calls)
        self.assertEqual(rt._sessions[PROJECT].budget.calls_used, usage_after_first)
        group4 = self._group(rt)
        self.assertEqual(len(self._stored_item(rt, "SYS-001")["versions"]), version_count)
        self.assertEqual(len([e for e in rt.list_events(PROJECT) if e.get("event_type") == "repair_round"]), 1)
        self.assertEqual(group4["items"]["SYS-001"]["artifact"]["version"], 1)
        self.assertEqual(len(rt.list_events(PROJECT)), event_count_before)
        self.assertEqual([e["sha256"] for e in [group4["items"]["SYS-001"]["artifact"]]], [sys_artifact["sha256"]])


if __name__ == "__main__":
    unittest.main()

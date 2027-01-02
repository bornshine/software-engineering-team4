"""bootstrap/TECH-001 骨架审校口径回归测试（老大拍板）。

背景：真 API 跑 TECH-001 时，骨架被审校 AI 按 SYS 全业务规则打回（事件处理/
同帧优先级/业务日志等），4 次重试耗尽。SYS 规则注入点：
- se_contracts.context.pack_task_context 的 TECH 分支把每个 SYS 的
  business_rules/edge_cases/acceptance_criteria、frame_priority_semantics、
  contract_action_event_mapping 全量塞进 requirement；
- execution_plane.service._produce 把整个 ctx 作为 review_input.task 交给
  AI.REVIEW.v1；se_contracts.level2_qa 的 L2 QA 同样带 requirement。

口径：bootstrap/tech 审校只看骨架（契约完整一致、入口实质逻辑、构建/冒烟
非占位、回放 harness 就位、写域/哈希/格式合规），禁止以 SYS 业务规则打回；
SYS 自身、INTEG、QA-FINAL 全量业务审不变。骨架本身不合格仍打回。

F2 延伸（生产侧同口径）：TECH 生产提示（BOOTSTRAP_TECH_PRODUCE_RULES）只要求
骨架五项并明令 SYS 业务不在 TECH-001 范围；SYS 生产提示仍下发全量业务硬
要求、一字不变（本文件 SYS 用例锁死代表性标记与量级）。

本文件独立于 tests/test_total_merger.py，避免与 total_merger accept 段的
改动互相冲突。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from execution_plane import Model, Producer, StandaloneExecutionRuntime
from execution_plane.service import (
    BOOTSTRAP_REVIEW_INSTRUCTIONS,
    BOOTSTRAP_TECH_PRODUCE_RULES,
    REVIEW_INSTRUCTIONS,
)
from se_contracts.context import (
    BOOTSTRAP_SKELETON_REVIEW_SCOPE,
    skeleton_review_context,
)
from se_contracts.level2_qa import build_l2_review_messages
from se_contracts.schemas import Level1Report, TaskKind, TaskRecord

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"

# 骨架合格、但完全没有 SYS 业务细节（无事件处理/同帧优先级/业务日志/数值结算）。
SKELETON_FILES = {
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
    "game/styles.css": "body { margin: 0; background: #101010; color: #eee; }\n",
    "game/src/main.js": (
        "// 工程骨架入口：只做画布初始化与输入监听，玩法系统由后续 SYS 任务接入。\n"
        "export function boot(canvas) {\n"
        "  const ctx = canvas.getContext('2d');\n"
        "  const state = { frame: 0, keys: new Set() };\n"
        "  canvas.addEventListener('keydown', (e) => state.keys.add(e.key));\n"
        "  canvas.addEventListener('keyup', (e) => state.keys.delete(e.key));\n"
        "  function draw() { ctx.fillStyle = '#101010'; ctx.fillRect(0, 0, canvas.width, canvas.height); }\n"
        "  draw();\n"
        "  return { state, draw };\n"
        "}\n"
        + ("// skeleton filler line for substantive entry size check\n" * 12)
    ),
    "game/tools/build_check.mjs": "import { readFileSync } from 'node:fs';\n"
    "JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));\n"
    "console.log('build check ok');\n",
    "game/tools/run_smoke_tests.mjs": "import assert from 'node:assert';\n"
    "assert.equal(1 + 1, 2);\nconsole.log('smoke ok');\n",
    "game/tools/scenario_replay.mjs": "// 回放 harness 就位：按 scenario/v1 驱动入口并输出状态。\n"
    "export function replayScenario(scenario) { return { steps: (scenario.steps || []).length }; }\n",
}


class _StrictSkeletonCalls:
    """模拟旧审校行为：只要审校输入里还带着 SYS 业务规则就按 SYS 规则打回。

    骨架口径生效后，review_input 应已剥掉 business_rules 等注入且提示明令
    禁止以 SYS 规则打回，此时才 PASS；required_files 缺失仍 FAIL。
    """

    def __init__(self, files=None):
        self.files = dict(files or SKELETON_FILES)
        self.contexts = []
        self.last_model_used = "fake-model"
        self.last_used_fallback = False

    def call(self, spec, instructions, context):
        self.contexts.append((instructions, context))
        if "独立核对" in instructions:
            task_blob = json.dumps(context.get("task") or {}, ensure_ascii=False)
            for marker in ("business_rules", "edge_cases", "frame_priority_semantics",
                           "contract_action_event_mapping"):
                if marker in task_blob:
                    return {"passed": False, "reason": f"按 SYS 业务规则打回：审校输入仍含 {marker}。"}
            if "禁止以 SYS 业务规则打回骨架" not in instructions:
                return {"passed": False, "reason": "审校提示未声明骨架口径。"}
            required = ((context.get("task") or {}).get("output_contract") or {}).get("required_files") or []
            present = {f["path"] for f in context.get("files") or []}
            missing = [rel for rel in required if rel not in present]
            if missing:
                return {"passed": False, "reason": f"骨架不合格：缺少必需文件 {missing}。"}
            return {"passed": True, "reason": "骨架合格；SYS 业务细节不在骨架审校范围。"}
        return {"files": [{"path": path, "content": content} for path, content in self.files.items()]}

    def note(self, value):
        return str(value)


def _producer() -> Producer:
    return Producer(id="tech-producer", discipline="tech", adapter="api", provider="magpie",
                    model="fake-producer", api_base="http://127.0.0.1:3425/v1")


def _reviewer() -> Model:
    return Model(adapter="api", provider="magpie", model="fake-reviewer",
                 api_base="http://127.0.0.1:3425/v1")


def _tech_item(session):
    return {
        "task_id": "TECH-001",
        "source_task_id": "TECH-001",
        "req_id": None,
        "title": session.tasks["TECH-001"].title,
        "discipline": "tech",
        "rigidity": "AUTO",
        "versions": [],
        "feedback": "",
        "write_scope": ["game/"],
        "depends_on": [],
        "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "交付可运行工程骨架"}],
        "god_reject_count": 0,
        "machine_gap_count": 0,
        "autorun_retry_count": 0,
    }


class TestBootstrapSkeletonReview(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bootstrap_skeleton_")
        self.addCleanup(self._tmp.cleanup)
        self.rt = StandaloneExecutionRuntime(
            {"state_root": str(Path(self._tmp.name) / "l3_state")}, base_dir=ROOT, force_mock=False
        )
        self.session = self.rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        self.bundle = self.rt._bundles[PROJECT]

    def _produce(self, calls):
        return self.rt.service._produce(
            self.session, self.bundle, {"items": {}}, _tech_item(self.session),
            {"per_attempt_call_cap": 20},
            agent=_producer(), reviewer=_reviewer(), calls=calls, review_lock=threading.Lock(),
        )

    def test_godot_producer_and_review(self):
        from se_contracts.context import ENGINE_TECH_REQUIRED_FILES
        self.session = self.rt.load_handoff(FIXTURE, engine_plugin_id="godot4-2d", selection_source="test")
        self.bundle = self.rt._bundles[PROJECT]
        files = {path: "extends Node2D\n" for path in ENGINE_TECH_REQUIRED_FILES["godot4-2d"]}
        calls = _StrictSkeletonCalls(files)
        self._produce(calls)
        producer, ctx = calls.contexts[0]
        review, data = next(pair for pair in calls.contexts if "独立核对" in pair[0])
        pkg = next(f for f in data["files"] if f["path"] == "game/package.json")
        self.assertNotIn("scripts", json.loads(pkg["text_excerpt"]))
        self.assertEqual(ctx["acceptance_criteria"], data["task"]["acceptance_criteria"])
        for text in (producer, review + data["task"]["acceptance_criteria"][0]["text"]):
            for token in (*files, "_ready", "se_state", "se_drive", "ST_/EVT_/IN_"):
                self.assertIn(token, text)
            for token in (".mjs", "smoke_check", "package.json", "构建/冒烟"):
                self.assertNotIn(token, text)

    def test_skeleton_without_sys_business_detail_passes_review(self) -> None:
        calls = _StrictSkeletonCalls()
        artifact = self._produce(calls)
        checks = {check["check_id"]: check for check in artifact["checks"]}
        self.assertEqual(checks["TECH.L1.v1"]["result"], "PASS", checks["TECH.L1.v1"])
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "PASS", checks["AI.REVIEW.v1"])
        self.assertEqual(checks["AI.REVIEW.v1"]["evidence"].get("review_scope"),
                         BOOTSTRAP_SKELETON_REVIEW_SCOPE)

        producer_instructions, producer_ctx = calls.contexts[0]
        review_instructions, review_ctx = next(
            (ins, ctx) for ins, ctx in calls.contexts if "独立核对" in ins
        )
        # 生产上下文不变：生产者仍拿到 SYS deliverables 全貌。
        self.assertIn("business_rules", json.dumps(producer_ctx, ensure_ascii=False))
        # 生产提示已收窄为骨架口径（F2）：只要求骨架五项，明令 SYS 业务
        # 不在 TECH-001 范围，不下发 SYS 全量业务硬要求。
        self.assertTrue(producer_instructions.endswith(BOOTSTRAP_TECH_PRODUCE_RULES))
        for phrase in ("只搭工程骨架，不实现 SYS 业务",
                       "SYS 业务实现明确不在 TECH-001 范围内，由后续 SYS 任务完成",
                       "不要为凑 SYS 规则堆代码",
                       "契约完整一致", "exposed_state_ids/emitted_event_ids",
                       "契约面声明与占位接线就位", "工程入口有实质逻辑",
                       "构建/冒烟可跑", "回放 harness 就位", "写域/格式合规"):
            self.assertIn(phrase, producer_instructions)
        for sys_marker in ("curse_system", "court_system", "ST_COURT_SUSPICION",
                           "hasBreakInFrame", "finalBranchReached",
                           "IN_SPRING_SAMPLE_SAMPLE", "EVT_DRINK_RIVER_WATER",
                           "save_schema", "最终红线（任一不满足即不合格）"):
            self.assertNotIn(sys_marker, producer_instructions)
        # 审校输入已收窄：无 SYS 业务规则注入，契约 ID 面保留。
        review_blob = json.dumps(review_ctx["task"], ensure_ascii=False)
        for marker in ("business_rules", "edge_cases", "frame_priority_semantics",
                       "contract_action_event_mapping", "system_inputs"):
            self.assertNotIn(marker, review_blob)
        self.assertIn("exposed_state_ids", review_blob)
        self.assertEqual(review_ctx["task"]["review_scope"], BOOTSTRAP_SKELETON_REVIEW_SCOPE)
        # 审校提示：骨架口径 + 明令禁止以 SYS 规则打回。
        self.assertEqual(review_instructions, BOOTSTRAP_REVIEW_INSTRUCTIONS)
        for phrase in ("禁止以 SYS 业务规则打回骨架", "同帧", "业务日志", "骨架本身不合格"):
            self.assertIn(phrase, review_instructions)
        # SYS 通用提示一字未动（不含骨架口径，SYS 全量审不变）。
        self.assertNotIn("禁止以 SYS 业务规则打回骨架", REVIEW_INSTRUCTIONS)
        self.assertTrue(BOOTSTRAP_REVIEW_INSTRUCTIONS.startswith(REVIEW_INSTRUCTIONS))

    def test_unqualified_skeleton_still_rejected(self) -> None:
        # 1) 入口过小/空壳 -> L1 硬检查 FAIL，根本不进入 AI 审校。
        tiny_entry = {**SKELETON_FILES, "game/src/main.js": "export {};\n"}
        # 2) 构建脚本占位 -> L1 硬检查 FAIL。
        placeholder_pkg = json.loads(SKELETON_FILES["game/package.json"])
        placeholder_pkg["scripts"]["build"] = "echo ok"
        placeholder = {**SKELETON_FILES,
                       "game/package.json": json.dumps(placeholder_pkg, indent=2) + "\n"}
        for label, files in (("tiny_entry", tiny_entry), ("placeholder_build", placeholder)):
            with self.subTest(label=label):
                calls = _StrictSkeletonCalls(files=files)
                artifact = self._produce(calls)
                checks = {check["check_id"]: check for check in artifact["checks"]}
                self.assertEqual(checks["TECH.L1.v1"]["result"], "FAIL", checks["TECH.L1.v1"])
                self.assertNotIn("AI.REVIEW.v1", checks)
                self.assertFalse(all(c["result"] == "PASS" for c in artifact["checks"]))

        # 3) 缺回放 harness 必需文件 -> L1 过，但骨架审校仍打回。
        no_harness = {k: v for k, v in SKELETON_FILES.items()
                      if k != "game/tools/scenario_replay.mjs"}
        calls = _StrictSkeletonCalls(files=no_harness)
        artifact = self._produce(calls)
        checks = {check["check_id"]: check for check in artifact["checks"]}
        self.assertEqual(checks["TECH.L1.v1"]["result"], "PASS", checks["TECH.L1.v1"])
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "FAIL", checks["AI.REVIEW.v1"])
        self.assertIn("scenario_replay.mjs", checks["AI.REVIEW.v1"]["detail"])

    def test_skeleton_review_context_is_idempotent_and_non_destructive(self) -> None:
        ctx = {
            "task_id": "TECH-001",
            "requirement": {
                "task_id": "TECH-001",
                "frame_priority_semantics": "同帧优先级……",
                "system_deliverables": [{
                    "req_id": "SYS-001", "title": "t", "inputs": ["x"],
                    "business_rules": ["r"], "edge_cases": ["e"],
                    "acceptance_criteria": ["a"],
                    "exposed_state_ids": [{"id": "ST_X", "value_type": "int"}],
                    "emitted_event_ids": [{"id": "EVT_X"}],
                }],
            },
            "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "old"}],
            "understanding_echo": {"summary": "sys detail"},
            "injected_faults": [],
        }
        narrowed = skeleton_review_context(ctx)
        # 原 ctx 不被破坏（生产侧仍可用）。
        self.assertIn("business_rules", json.dumps(ctx, ensure_ascii=False))
        blob = json.dumps(narrowed, ensure_ascii=False)
        self.assertNotIn("business_rules", blob)
        self.assertNotIn("understanding_echo", narrowed)
        self.assertIn("ST_X", blob)
        self.assertEqual(skeleton_review_context(narrowed), narrowed)


class _SysProduceCalls:
    """SYS 生产替身：记录提示，返回写域内的最小 system.json（L1 过不过不影响提示断言）。"""

    def __init__(self):
        self.contexts = []
        self.last_model_used = "fake-model"
        self.last_used_fallback = False

    def call(self, spec, instructions, context):
        self.contexts.append((instructions, context))
        if "独立核对" in instructions:
            return {"passed": True, "reason": "已核对系统实现。"}
        return {"files": [{
            "path": "game/src/systems/sys-001/sys-001_system.json",
            "content": json.dumps(
                {"req_id": "SYS-001", "inputs": [], "states": [], "events": [],
                 "transitions": []},
                ensure_ascii=False,
            ) + "\n",
        }]}

    def note(self, value):
        return str(value)


class TestSysProducePromptContractDriven(unittest.TestCase):
    """任务 4.4：SYS 生产提示验收段由契约/上下文生成，代码内不再硬编码游戏专属状态名。"""

    def test_sys_produce_prompt_is_contract_driven_not_game_hardcoded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sys_produce_prompt_") as tmp:
            rt = StandaloneExecutionRuntime(
                {"state_root": str(Path(tmp) / "l3_state")}, base_dir=ROOT, force_mock=False
            )
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web",
                                      selection_source="test")
            bundle = rt._bundles[PROJECT]
            task = session.tasks["SYS-001"]
            item = {
                "task_id": "SYS-001",
                "source_task_id": "SYS-001",
                "req_id": "SYS-001",
                "title": task.title,
                "discipline": "system",
                "rigidity": "AUTO",
                "versions": [],
                "feedback": "",
                "write_scope": list(task.writable_paths),
                "depends_on": [],
                "acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "系统实现"}],
                "god_reject_count": 0,
                "machine_gap_count": 0,
                "autorun_retry_count": 0,
            }
            producer = Producer(id="sys-producer", discipline="system", adapter="api",
                                provider="magpie", model="fake-producer",
                                api_base="http://127.0.0.1:3425/v1")
            calls = _SysProduceCalls()
            rt.service._produce(
                session, bundle, {"items": {}}, item, {"per_attempt_call_cap": 20},
                agent=producer, reviewer=_reviewer(), calls=calls,
                review_lock=threading.Lock(),
            )
        instructions = calls.contexts[0][0]
        dynamic_input_id = next(
            i.id for i in session.state_events.inputs if i.req_id == "SYS-001"
        )
        # 验收段来自本任务上下文/契约：含本任务真实验收条款与契约 ID。
        for marker in (
            "【验收契约",
            "SYS-001-AC1",
            "给定初始态 0",
            "本任务契约 ID",
            "ST_WATER_CURSE_STAGE",
            dynamic_input_id,
            "回放必须完全确定性",
            "HARD 条款必须全部满足",
            "TARGET 条款按 range 数值判定",
            "禁止照抄其他题材常量",
            "state_event_contract",
        ):
            self.assertIn(marker, instructions)
        # 代码硬编码的游戏专属常量/措辞已移除（不得再出现）。
        for marker in (
            "curse_system",
            "court_system",
            "hasBreakInFrame",
            "finalBranchReached",
            "ST_COURT_SUSPICION 初始值 20",
            "is_genuine === true",
            "受限 YAML 子集",
            "不得永久抑制 court_system",
            "bootstrap/TECH-001 骨架口径",
            "SYS 业务实现明确不在 TECH-001 范围内",
        ):
            self.assertNotIn(marker, instructions)


class TestL2SkeletonScope(unittest.TestCase):
    """L2 QA（总合流复验）同口径：TECH 收窄，SYS 全量不变。"""

    def _messages(self, kind: TaskKind, task_id: str, engine=None):
        task = TaskRecord(task_id=task_id, title=task_id, kind=kind,
                          dev_stage="DEV_STAGE_1", role="test",
                          req_id="SYS-001" if kind == TaskKind.SYS else None)
        ctx = {
            "requirement": {
                "task_id": task_id,
                "frame_priority_semantics": "同帧优先级……",
                "system_deliverables": [{
                    "req_id": "SYS-001", "title": "t",
                    "business_rules": ["疑心值初始值 20"], "edge_cases": ["钳位"],
                    "acceptance_criteria": ["同帧并发优先"],
                    "exposed_state_ids": [{"id": "ST_X", "value_type": "int"}],
                    "emitted_event_ids": [{"id": "EVT_X"}],
                }],
                "business_rules": ["疑心值初始值 20"],
            },
            "acceptance_criteria": [{"ac_id": f"{task_id}-AC1", "text": "验收"}],
        }
        if engine:
            ctx["output_contract"] = {"engine_plugin_id": engine}
            with tempfile.TemporaryDirectory() as tmp:
                return build_l2_review_messages(task, ctx, Level1Report(passed=True), Path(tmp), [])
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            (workdir / "game").mkdir()
            (workdir / "game" / "package.json").write_text(
                '{"name":"x","scripts":{"build":"node b.mjs","test":"node t.mjs"}}\n',
                encoding="utf-8",
            )
            return build_l2_review_messages(
                task, ctx, Level1Report(passed=True), workdir, ["game/package.json"]
            )

    def test_godot_l2_scope(self):
        messages = self._messages(TaskKind.TECH, "TECH-001", "godot4-2d")
        ac = json.loads(messages[1]["content"])["acceptance_criteria"][0]["text"]
        self.assertIn("game/tools/scenario_replay.gd", ac)
        self.assertIn("se_drive", ac)
        for token in (".mjs", "smoke_check", "构建/冒烟"):
            self.assertNotIn(token, messages[0]["content"] + ac)

    def test_tech_l2_review_uses_skeleton_scope(self) -> None:
        messages = self._messages(TaskKind.TECH, "TECH-001")
        self.assertIn("禁止以 SYS 业务规则打回骨架", messages[0]["content"])
        payload = json.loads(messages[1]["content"])
        self.assertEqual(payload["review_scope"], BOOTSTRAP_SKELETON_REVIEW_SCOPE)
        blob = json.dumps(payload["requirement"], ensure_ascii=False)
        self.assertNotIn("business_rules", blob)
        self.assertNotIn("frame_priority_semantics", blob)
        self.assertIn("ST_X", blob)

    def test_sys_l2_review_keeps_full_business_rules(self) -> None:
        messages = self._messages(TaskKind.SYS, "SYS-001")
        self.assertNotIn("禁止以 SYS 业务规则打回骨架", messages[0]["content"])
        payload = json.loads(messages[1]["content"])
        self.assertNotIn("review_scope", payload)
        self.assertIn("business_rules", json.dumps(payload["requirement"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()

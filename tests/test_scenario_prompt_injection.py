"""验收回放场景原文注入生产/审校提示（通用机制）回归测试。

背景：SYS 真生产反复把回放语义写反。核查结论：
- _produce 里 author_scenarios_for_sys 把场景写进本次 root 的
  game/tests/scenarios/<req>/index.yaml 并返回同一批 specs，经
  pack_task_context(scenario_payloads=...) 进入 ctx["scenarios_readonly"]；
  同一次 _produce 的 L1（run_level1_checks_guarded -> level1）用
  load_scenarios_from_dir(root, req) 读回同一文件回放——下发与 L1 验收
  同源同批（本文件集成用例锁死这一点）。
- 但场景此前只埋在 ctx 里随上下文整体下发，提示文本（replay_rules /
  REVIEW_INSTRUCTIONS）从未引用 scenarios_readonly，模型只按硬编码规则
  散文实现。本机制把场景原文（JSON，含 initial_state/steps/actions/
  expect/covers）显式写进生产提示并指令逐条自检，审校提示同步包含；
  无场景不注入空段（TECH 骨架提示一字不变）。

注：total_verify 的 _ensure_scenarios 在总工程无现成场景时另行 author
（真模式带 qa_config 时可能与生产下发批不同），不在本文件领地内，见报告。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane import Model, Producer, StandaloneExecutionRuntime
from execution_plane.service import (
    _inject_e8_failure_feedback,
    _sys_input_prompt,
    _normalize_sys_inputs,
    artifact_bytes,
    BOOTSTRAP_REVIEW_INSTRUCTIONS,
    BOOTSTRAP_TECH_PRODUCE_RULES,
)
from se_contracts.context import SCENARIO_PROMPT_HEADING, scenario_prompt_section
from se_contracts.scenario_runner import author_scenarios_for_sys, load_scenarios_from_dir

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"

# 任意非 SYS-001 的通用场景形状：机制不得写死具体任务/系统。
GENERIC_SCENARIOS = [
    {
        "schema_version": "scenario/v1",
        "scenario_id": "SYS-900-S01",
        "req_id": "SYS-900",
        "covers": ["SYS-900-AC1", "SYS-900-AC2"],
        "initial_state": {"ST_ALPHA": 5},
        "steps": [
            {"frame": 1, "actions": [{"input": "IN_PUSH", "context": {"amount": 3}}]},
            {"frame": 2, "actions": [{"inject_event": "EVT_RESET"}]},
        ],
        "expect": {
            "final_state": {"ST_ALPHA": 0},
            "events_include": ["EVT_DONE"],
            "events_exclude": ["EVT_FAIL"],
        },
    }
]


def _extract_scenarios_json(section: str):
    """从提示段中解析出场景 JSON 数组原文。"""
    start = section.index("[\n")
    end = section.rindex("\n]") + 2
    return json.loads(section[start:end])


class TestScenarioPromptSectionHelper(unittest.TestCase):
    def test_no_scenarios_no_section(self) -> None:
        for empty in (None, [], [{}], ["not-a-dict"], {}, "scenarios", 0):
            with self.subTest(empty=repr(empty)):
                self.assertEqual(scenario_prompt_section(empty), "")
                self.assertEqual(scenario_prompt_section(empty, audience="review"), "")

    def test_produce_section_carries_verbatim_scenarios_and_self_check(self) -> None:
        section = scenario_prompt_section(GENERIC_SCENARIOS)
        self.assertIn(SCENARIO_PROMPT_HEADING, section)
        # 原文逐字段保留：steps/actions/expect/covers/initial_state 一字不改。
        self.assertEqual(_extract_scenarios_json(section), GENERIC_SCENARIOS)
        for phrase in ("逐条自检", "initial_state", "frame", "actions",
                       "expect.final_state", "events_include", "events_exclude",
                       "covers", "语义方向不得写反", "不得改写、弱化或硬编码命中 expect",
                       "scenarios_readonly"):
            self.assertIn(phrase, section)

    def test_review_section_carries_same_scenarios_and_review_directive(self) -> None:
        section = scenario_prompt_section(GENERIC_SCENARIOS, audience="review")
        self.assertIn(SCENARIO_PROMPT_HEADING, section)
        self.assertEqual(_extract_scenarios_json(section), GENERIC_SCENARIOS)
        for phrase in ("逐条对照", "静态推演", "不要求实跑回放",
                       "expect.final_state", "covers", "判 FAIL", "scenario_id"):
            self.assertIn(phrase, section)
        # 生产/审校指令不同口径，不串话。
        self.assertNotIn("输出前必须逐条自检", section)

    def test_section_does_not_mutate_input(self) -> None:
        scenarios = json.loads(json.dumps(GENERIC_SCENARIOS))
        scenario_prompt_section(scenarios)
        self.assertEqual(scenarios, GENERIC_SCENARIOS)


class _RecordingCalls:
    def __init__(self, files):
        self.files = dict(files)
        self.contexts = []
        self.last_model_used = "fake-model"
        self.last_used_fallback = False

    def call(self, spec, instructions, context):
        self.contexts.append((instructions, context))
        if "独立核对" in instructions:
            return {"passed": True, "reason": "已逐条核对场景原文。"}
        return {"files": [{"path": p, "content": c} for p, c in self.files.items()]}

    def note(self, value):
        return str(value)


def _runtime(tmp: str) -> StandaloneExecutionRuntime:
    return StandaloneExecutionRuntime(
        {"state_root": str(Path(tmp) / "l3_state")}, base_dir=ROOT, force_mock=False
    )


def _item(task, discipline: str, write_scope):
    return {
        "task_id": task.task_id,
        "source_task_id": task.task_id,
        "req_id": task.req_id,
        "title": task.title,
        "discipline": discipline,
        "rigidity": "AUTO",
        "versions": [],
        "feedback": "",
        "write_scope": list(write_scope),
        "depends_on": [],
        "acceptance_criteria": [{"ac_id": f"{task.task_id}-AC1", "text": "验收"}],
        "god_reject_count": 0,
        "machine_gap_count": 0,
        "autorun_retry_count": 0,
    }


def _reviewer() -> Model:
    return Model(adapter="api", provider="magpie", model="fake-reviewer",
                 api_base="http://127.0.0.1:3425/v1")


class TestSysProduceReviewPromptInjection(unittest.TestCase):
    """SYS 集成：生产与审校提示都显式带同一批场景原文，且与 L1 回放同源。"""

    def test_godot_sys_inputs_and_qa_rework(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = _runtime(tmp)
            session = rt.load_handoff(FIXTURE, engine_plugin_id="godot4-2d",
                                      selection_source="test")
            bundle = rt._bundles[PROJECT]
            task = session.tasks["SYS-002"]
            req = next(r for r in bundle.system_requirements.stage_deliverables
                       if r.req_id == task.req_id)
            self.assertEqual(_sys_input_prompt({"requirement": {"inputs": req.inputs}}), "")
            inputs = ["IN_PRESS", "IN_RELEASE", "se_drive"]
            req.inputs = inputs
            producer = Producer(id="sys-producer", discipline="system", adapter="api",
                                provider="magpie", model="fake-producer",
                                api_base="http://127.0.0.1:3425/v1")
            finding = {"result": "FAIL", "evidence": "实际 [IN_IN_PRESS_2,IN_IN_RELEASE_2,IN_SE_DRIVE_2]",
                       "fix_hint": "保持 se_drive 小写"}
            failure = {"detail": "摘要", "evidence": {"l2_failures": ["[SYS-002] 输入清单错误"], "findings": [
                {"task_id": "SYS-002", "finding": finding},
                {"task_id": "SYS-001", "finding": {"evidence": "其他任务"}},
                {"task_id": "SYS-002", "finding": {"result": "PASS", "evidence": "已通过"}},
            ]}}
            for route in ("initial", "e8", "total"):
                with self.subTest(route=route):
                    item = _item(task, "system", task.writable_paths)
                    group = {"items": {task.task_id: item}}
                    if route == "e8":
                        _inject_e8_failure_feedback(group, failure)
                    elif route == "total":
                        group["last_total_rejection"] = {"failure": failure}
                        item["feedback"] = ["摘要"]
                    calls = _RecordingCalls({})
                    with patch.object(calls, "call", side_effect=StopIteration) as call:
                        with self.assertRaises(StopIteration):
                            rt.service._produce(session, bundle, group, item,
                                                {"per_attempt_call_cap": 20},
                                                agent=producer, calls=calls)
                    _, prompt, ctx = call.call_args.args
                    self.assertIn("requirement.inputs = " + json.dumps(inputs), prompt)
                    self.assertIn("逐字复制 requirement.inputs", prompt)
                    self.assertIn("不得改名", prompt)
                    self.assertIn("前缀或后缀", prompt)
                    if route == "initial":
                        self.assertEqual(ctx["previous_feedback"], [])
                    else:
                        feedback = " ".join(ctx["previous_feedback"])
                        self.assertIn("输入清单错误", feedback)
                        self.assertIn(json.dumps(finding, ensure_ascii=False), feedback)
                        self.assertNotIn("其他任务", feedback)
                        self.assertNotIn("已通过", feedback)

            path = "game/src/systems/sys-002/sys-002_system.json"
            renamed = ["IN_IN_PRESS_2", "IN_IN_RELEASE_2", "IN_SE_DRIVE_2"]
            doc = {"inputs": renamed, "transitions": [{"on_input": renamed[0]}]}
            calls = _RecordingCalls({path: json.dumps(doc)})
            expected = dict(doc, inputs=inputs)

            def failing_l1(session, bundle, task, manifest, root, *args, **kwargs):
                self.assertEqual(json.loads((root / path).read_bytes()), expected)
                return SimpleNamespace(passed=False, manual_required=[],
                                       model_dump=lambda mode: {"passed": False})

            with patch("execution_plane.service.run_level1_checks_guarded", side_effect=failing_l1):
                artifact = rt.service._produce(
                    session, bundle, {"items": {}}, _item(task, "system", task.writable_paths),
                    {"per_attempt_call_cap": 20}, agent=producer, calls=calls)
            self.assertEqual(json.loads(artifact_bytes(artifact["files"][0])), expected)
            self.assertEqual(artifact["checks"][0]["result"], "FAIL")
            self.assertEqual(artifact["sys_input_normalizations"], [
                {"path": path, "round": 0, "source": "requirement.inputs",
                 "before": renamed, "after": inputs}])

    def test_sys_normalization_scope_and_idempotence(self):
        path = "game/src/systems/sys-002/sys-002_system.json"
        entries = [{"path": path, "content": {}},
                   {"path": path, "content": "{"},
                   {"path": path.replace("002", "001"), "content": "{}"}]
        original = [dict(entry) for entry in entries]
        self.assertEqual(_normalize_sys_inputs(entries, "SYS-002", None, 0), [])
        self.assertEqual(entries, original)
        changes = _normalize_sys_inputs(entries, "SYS-002", [], 1)
        self.assertEqual(changes[0]["round"], 1)
        self.assertEqual(json.loads(entries[0]["content"]), {"inputs": []})
        self.assertEqual(entries[1:], original[1:])
        self.assertEqual(_normalize_sys_inputs(entries, "SYS-002", [], 2), [])

    def test_sys_prompts_carry_authored_scenarios_verbatim(self) -> None:
        with tempfile.TemporaryDirectory(prefix="scenario_prompt_sys_") as tmp:
            rt = _runtime(tmp)
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web",
                                      selection_source="test")
            bundle = rt._bundles[PROJECT]
            task = session.tasks["SYS-001"]
            calls = _RecordingCalls({
                "game/src/systems/sys-001/sys-001_system.json": json.dumps(
                    {"req_id": "SYS-001", "inputs": [], "states": [],
                     "events": [], "transitions": []},
                    ensure_ascii=False,
                ) + "\n",
            })
            producer = Producer(id="sys-producer", discipline="system", adapter="api",
                                provider="magpie", model="fake-producer",
                                api_base="http://127.0.0.1:3425/v1")
            passing_l1 = SimpleNamespace(
                passed=True, manual_required=False,
                model_dump=lambda mode="json": {"passed": True},
            )
            # 只隔离 L1 判定以便进入审校；场景 author/pack/提示组装走真实路径。
            with patch("execution_plane.service.run_level1_checks_guarded",
                       return_value=passing_l1):
                rt.service._produce(
                    session, bundle, {"items": {}},
                    _item(task, "system", task.writable_paths),
                    {"per_attempt_call_cap": 20},
                    agent=producer, reviewer=_reviewer(), calls=calls,
                    review_lock=threading.Lock(),
                )

            produce_instructions, produce_ctx = calls.contexts[0]
            review_instructions, review_ctx = next(
                (ins, ctx) for ins, ctx in calls.contexts if "独立核对" in ins
            )
            dispatched = produce_ctx["scenarios_readonly"]
            self.assertTrue(dispatched, "SYS ctx 应带下发场景")

            # 同源锁死：独立 author + load（L1 回放的读法）得到同一批场景原文。
            sys_item = next(
                s for s in bundle.system_requirements.stage_deliverables
                if s.req_id == task.req_id
            )
            with tempfile.TemporaryDirectory(prefix="scenario_prompt_author_") as atmp:
                author_scenarios_for_sys(
                    bundle, sys_item, session.state_events, Path(atmp)
                )
                replayed = [
                    sc.model_dump(mode="json")
                    for sc in load_scenarios_from_dir(Path(atmp), task.req_id)
                ]
            self.assertEqual(dispatched, replayed)

            # 生产提示：场景原文显式注入 + 逐条自检指令，原硬要求仍在。
            self.assertIn(SCENARIO_PROMPT_HEADING, produce_instructions)
            self.assertEqual(_extract_scenarios_json(produce_instructions), dispatched)
            self.assertIn("逐条自检", produce_instructions)
            self.assertIn("硬性要求（必须全部满足）：", produce_instructions)
            for sc in dispatched:
                self.assertIn(sc["scenario_id"], produce_instructions)
                for ac in sc["covers"]:
                    self.assertIn(ac, produce_instructions)

            # 审校提示：同步包含同一批场景原文 + 逐条核对指令。
            self.assertIn(SCENARIO_PROMPT_HEADING, review_instructions)
            self.assertEqual(_extract_scenarios_json(review_instructions), dispatched)
            self.assertIn("逐条对照", review_instructions)
            self.assertEqual(review_ctx["task"]["scenarios_readonly"], dispatched)


# TECH 骨架合格文件（无场景）：提示必须一字不变、不注入空段。
TECH_FILES = {
    "game/package.json": json.dumps(
        {"name": "xiyou-nverguo", "version": "1.0.0", "type": "module",
         "scripts": {"build": "node tools/build_check.mjs",
                     "test": "node tools/run_smoke_tests.mjs"}},
        indent=2, ensure_ascii=False,
    ) + "\n",
    "game/index.html": (
        "<!doctype html>\n<html><head><link rel=\"stylesheet\" href=\"./styles.css\"></head>\n"
        "<body><canvas id=\"stage\"></canvas>\n"
        "<script type=\"module\" src=\"./src/main.js\"></script></body></html>\n"
    ),
    "game/styles.css": "body { margin: 0; background: #101010; color: #eee; }\n",
    "game/src/main.js": (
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


class TestNoScenarioNoInjection(unittest.TestCase):
    """无验收回放场景的任务（TECH 骨架）：生产/审校提示不注入空段、一字不变。"""

    def test_tech_prompts_unchanged_without_scenarios(self) -> None:
        with tempfile.TemporaryDirectory(prefix="scenario_prompt_tech_") as tmp:
            rt = _runtime(tmp)
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web",
                                      selection_source="test")
            bundle = rt._bundles[PROJECT]
            task = session.tasks["TECH-001"]
            calls = _RecordingCalls(TECH_FILES)
            producer = Producer(id="tech-producer", discipline="tech", adapter="api",
                                provider="magpie", model="fake-producer",
                                api_base="http://127.0.0.1:3425/v1")
            rt.service._produce(
                session, bundle, {"items": {}}, _item(task, "tech", ["game/"]),
                {"per_attempt_call_cap": 20},
                agent=producer, reviewer=_reviewer(), calls=calls,
                review_lock=threading.Lock(),
            )
        produce_instructions, produce_ctx = calls.contexts[0]
        review_instructions, _ = next(
            (ins, ctx) for ins, ctx in calls.contexts if "独立核对" in ins
        )
        self.assertEqual(produce_ctx["scenarios_readonly"], [])
        self.assertNotIn(SCENARIO_PROMPT_HEADING, produce_instructions)
        self.assertNotIn(SCENARIO_PROMPT_HEADING, review_instructions)
        self.assertTrue(produce_instructions.endswith(BOOTSTRAP_TECH_PRODUCE_RULES))
        self.assertEqual(review_instructions, BOOTSTRAP_REVIEW_INSTRUCTIONS)


if __name__ == "__main__":
    unittest.main()

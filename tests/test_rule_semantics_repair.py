# -*- coding: utf-8 -*-
"""T1–T4 验证规则语义修复专项测试（共享规则运行时、staged 两阶段、
真实入口契约严格口径、裁决权归属/可注册匹配器、结构化失败定位）。

全部为本地确定性夹具/Node 断言，不调用真实 API。
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane.integ_runtime import static_violations
from execution_plane.repair import localize_repair_scope
from se_contracts import acceptance_contract as ac
from se_contracts import level1 as l1
from se_contracts.acceptance_contract import (
    compile_contract,
    list_check_matchers,
    register_check_matcher,
    resolve_check_id,
)
from se_contracts.contract_checks import (
    apply_contract_strength,
    evaluate_contract_items,
    item_verdict_owner,
)
from se_contracts.entry_contract import (
    ENTRY_CONTRACT_VERSION,
    check_godot_entry_contract,
    check_html_entry_contract,
    is_legal_entry_state,
)
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import _apply_grounding_review, build_l2_review_messages
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    Level1Report,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)
from se_contracts.scenario_runner import run_scenarios_replay_with_evidence

ROOT = Path(__file__).resolve().parents[1]
RULE_RUNTIME = ROOT / "se_contracts" / "templates" / "rule_runtime.mjs"
ONE_CLICK_HTML = (
    "<!doctype html><html><body>"
    '<button data-testid="game-start" type="button">开始</button>'
    '<output data-testid="game-state" data-game-state="playing"></output>'
    '<script type="module" src="./src/main.js"></script>'
    "</body></html>"
)
GOOD_JS = (
    "const btn = document.querySelector('[data-testid=\"game-start\"]');\n"
    "const st = document.querySelector('[data-testid=\"game-state\"]');\n"
    "let progress = 0;\n"
    "if (btn && st) btn.addEventListener('click', () => { progress += 1; "
    "st.dataset.gameState = progress >= 1 ? 'won' : 'playing'; });\n"
)


def _run_node(script: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="rule_rt_") as tmp:
        runner = Path(tmp) / "run.mjs"
        runner.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            ["node", str(runner)], capture_output=True, text=True,
            encoding="utf-8", timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(f"node script failed: {proc.stderr}\n{proc.stdout}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


class SharedRuleRuntimeT1Test(unittest.TestCase):
    def test_operators_staged_clamp_and_frame_policy_in_shared_runtime(self) -> None:
        uri = RULE_RUNTIME.as_uri()
        out = _run_node(
            f"""
import {{ canonInput, toComparableNumber, whenStateConditionMatches, createRuntime }} from {json.dumps(uri)};
const diag = [];
const matches = [
  whenStateConditionMatches(2, {{lt: 3}}, 'ST_X', 0, diag),
  whenStateConditionMatches(3, {{lt: 3}}, 'ST_X', 0, diag),
  whenStateConditionMatches(5, {{gte: 1, lte: 5}}, 'ST_X', 0, diag),
  whenStateConditionMatches('ST_A', {{in: ['ST_A', 'ST_B']}}, 'ST_X', 0, diag),
  whenStateConditionMatches(1, {{eq: 1, ne: 2}}, 'ST_X', 0, diag),
];
const transitions = [
  {{ on_input: 'IN_A', when_state: {{ST_X: {{lt: 3}}}}, set_state: {{ST_X: '+1'}} }},
  {{ on_input: 'IN_A', when_state: {{ST_X: {{gte: 1}}}}, set_state: {{ST_X: '+1'}} }},
];
const seq = createRuntime({{ transitions, initial_state: {{ ST_X: 0 }} }});
const seqOut = seq.step({{ ST_X: 0 }}, {{ input: 'IN_A' }});
const staged = createRuntime({{ transitions, initial_state: {{ ST_X: 0 }}, eval_mode: 'staged' }});
const stagedOut = staged.step({{ ST_X: 0 }}, {{ input: 'IN_A' }});
const postSpec = {{
  eval_mode: 'staged',
  initial_state: {{ ST_X: 0, ST_Y: 'idle' }},
  transitions: [
    {{ on_input: 'IN_A', set_state: {{ ST_X: '+1' }} }},
    {{ phase: 'post', when_state: {{ST_X: {{gte: 1}}}}, set_state: {{ST_Y: 'done'}}, emit_events: ['EVT_DONE'] }},
  ],
}};
const post = createRuntime(postSpec);
const postOut = post.step({{ ST_X: 0, ST_Y: 'idle' }}, {{ input: 'IN_A' }});
const clampSpec = {{
  transitions: [{{ on_input: 'IN_INC', set_state: {{ ST_N: '+1' }}, clamp: {{ ST_N: [0, 3] }} }}],
}};
const clampRt = createRuntime(clampSpec);
const clampOut = clampRt.step({{ ST_N: 3 }}, {{ input: 'IN_INC' }});
const fpSpec = {{
  frame_policy: {{ break_priority_event: 'EVT_BREAK', suppressed_on_break: ['EVT_SIDE'] }},
  transitions: [{{ on_input: 'IN_BREAK', set_state: {{ ST_X: '+1' }}, emit_events: ['EVT_BREAK', 'EVT_SIDE'] }}],
}};
const fp = createRuntime(fpSpec);
const fpOut = fp.stepFrame({{ ST_X: 0 }}, [{{ input: 'IN_BREAK' }}]);
process.stdout.write(JSON.stringify({{
  canon: [canonInput('in_a'), canonInput(' IN-A '), canonInput('IN_IN_A'), canonInput('IN_SE_DRIVE')],
  nums: [toComparableNumber('+2'), toComparableNumber('-1.5'), toComparableNumber(3)],
  matches,
  seqX: seqOut.state.ST_X,
  stagedX: stagedOut.state.ST_X,
  post: {{ x: postOut.state.ST_X, y: postOut.state.ST_Y, events: postOut.emitted }},
  clampN: clampOut.state.ST_N,
  frameEvents: fpOut.emitted,
}}));
"""
        )
        self.assertEqual(out["canon"], ["in_a", "IN-A", "IN_A", "se_drive"])
        self.assertEqual(out["nums"], [2, -1.5, 3])
        self.assertEqual(out["matches"], [True, False, True, True, True])
        self.assertEqual(out["seqX"], 2)        # sequential：前序更新后第二条立即命中
        self.assertEqual(out["stagedX"], 1)     # staged 阶段1基于动作前快照：只推进一档
        self.assertEqual(out["post"], {"x": 1, "y": "done", "events": ["EVT_DONE"]})
        self.assertEqual(out["clampN"], 3)
        self.assertEqual(out["frameEvents"], ["EVT_BREAK"])

    def test_node_and_python_staged_replay_agree(self) -> None:
        spec = {
            "eval_mode": "staged",
            "initial_state": {"ST_X": 0, "ST_Y": "idle"},
            "transitions": [
                {"on_input": "IN_A", "set_state": {"ST_X": "+1"}},
                {"phase": "post", "when_state": {"ST_X": {"gte": 1}},
                 "set_state": {"ST_Y": "done"}, "emit_events": ["EVT_DONE"]},
            ],
        }
        scenario = {
            "schema_version": "scenario/v1",
            "scenario_id": "staged-parity",
            "req_id": "SYS-001",
            "covers": ["SYS-001-AC1"],
            "initial_state": {"ST_X": 0, "ST_Y": "idle"},
            "steps": [{"frame": 1, "actions": [{"input": "IN_A"}]}],
            "expect": {
                "final_state": {"ST_X": 1, "ST_Y": "done"},
                "events_include": ["EVT_DONE"],
                "events_exclude": [],
            },
        }
        uri = RULE_RUNTIME.as_uri()
        from se_contracts.schemas import ScenarioSpec

        with tempfile.TemporaryDirectory(prefix="staged_parity_") as tmp:
            workdir = Path(tmp)
            impl_path = workdir / "game" / "src" / "systems" / "sys-001" / "sys-001_system.json"
            impl_path.parent.mkdir(parents=True)
            impl_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
            py_ok, py_errs, py_ev = run_scenarios_replay_with_evidence(
                [ScenarioSpec.model_validate(scenario)],
                workdir, "SYS-001", replay_cmd=None, is_mock_mode=True,
            )
            self.assertTrue(py_ok, py_errs)
            py_res = py_ev["per_scenario_results"][0]

            runner_root = Path(tmp) / "mjs"
            runner_root.mkdir()
            spec_p = runner_root / "spec.json"
            scen_p = runner_root / "scenario.json"
            spec_p.write_text(json.dumps(spec), encoding="utf-8")
            scen_p.write_text(json.dumps(scenario), encoding="utf-8")
            script = (
                "import fs from 'node:fs';\n"
                f"import {{ applyTransitions }} from {json.dumps(uri)};\n"
                "const spec = JSON.parse(fs.readFileSync(process.argv[2], 'utf-8'));\n"
                "const scenario = JSON.parse(fs.readFileSync(process.argv[3], 'utf-8'));\n"
                "const out = applyTransitions(scenario, spec.transitions, spec.initial_state, {}, spec.eval_mode);\n"
                "process.stdout.write(JSON.stringify(out));\n"
            )
            runner = runner_root / "runner.mjs"
            runner.write_text(script, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(runner), str(spec_p), str(scen_p)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            node_res = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(py_res["final_state"]["ST_X"], node_res["state"]["ST_X"])
        self.assertEqual(py_res["final_state"]["ST_Y"], node_res["state"]["ST_Y"])
        self.assertEqual(py_res["emitted_events"], node_res["emitted"])
        self.assertEqual(py_res["final_state"], {"ST_X": 1, "ST_Y": "done"})

    def test_integ_static_gate_requires_shared_rule_runtime_and_entry_contract(self) -> None:
        hand_written = (
            "function transitionMatchesState(state, when) { return state.ST_X === when.ST_X; }\n"
            "function whenStateConditionMatches() {}\n"
            "export const systems = [];\n"
        )
        violations = static_violations(
            [{"path": "game/src/main.js", "text": hand_written}],
            system_declarations=["game/src/systems/sys-001/sys-001_system.json"],
        )
        self.assertTrue(any("规则运行时" in v or "rule_runtime" in v for v in violations), violations)

        imported = (
            "import { createRuntime } from './platform/rule_runtime.mjs';\n"
            "export { createRuntime };\n"
            "export const systems = [];\n"
            "if (typeof document !== 'undefined') {\n"
            "  const btn = document.querySelector('[data-testid=\"game-start\"]');\n"
            "  const st = document.querySelector('[data-testid=\"game-state\"]');\n"
            "  let progress = 0;\n"
            "  if (btn && st) btn.addEventListener('click', () => { progress += 1; "
            "st.dataset.gameState = progress >= 1 ? 'won' : 'playing'; });\n"
            "}\n"
        )
        runtime_test = (
            "import assert from 'node:assert/strict';\n"
            "import { readFileSync } from 'node:fs';\n"
            "const sys001 = JSON.parse(readFileSync(new URL('../../src/systems/sys-001/sys-001_system.json', import.meta.url), 'utf8'));\n"
            "const sys002 = JSON.parse(readFileSync(new URL('../../src/systems/sys-002/sys-002_system.json', import.meta.url), 'utf8'));\n"
            "assert.ok(Array.isArray(sys001.transitions));\n"
            "assert.ok(sys002.transitions.length > 0);\n"
        )
        dom_smoke = (
            "import assert from 'node:assert/strict';\n"
            "export const smokeReady = true;\n"
            "assert.equal(smokeReady, true);\n"
        )
        compliant = [
            {"path": "game/src/main.js", "text": imported},
            {"path": "game/index.html", "text": ONE_CLICK_HTML},
            {"path": "game/tests/integration/runtime_integration.test.mjs",
             "text": runtime_test},
            {"path": "game/tests/integration/main_dom_smoke.test.mjs",
             "text": dom_smoke},
        ]
        self.assertEqual(
            static_violations(
                compliant,
                system_declarations=["game/src/systems/sys-001/sys-001_system.json"],
            ),
            [],
        )
        bad_entry = static_violations(
            [
                {"path": "game/src/main.js", "text": "export const systems = [];\n"},
                {"path": "game/index.html", "text": "<html><body><script src='./src/main.js'></script></body></html>"},
            ],
            system_declarations=[],
        )
        self.assertTrue(any("真实入口" in v or "game-start" in v for v in bad_entry), bad_entry)


class EntryContractStrictT3Test(unittest.TestCase):
    def test_state_value_legality_and_strict_html_check(self) -> None:
        self.assertEqual(ENTRY_CONTRACT_VERSION, "real-entry/v1")
        self.assertTrue(is_legal_entry_state("playing"))
        self.assertTrue(is_legal_entry_state("playing:day1"))
        self.assertFalse(is_legal_entry_state("playing:day1", allow_suffix=False))
        self.assertFalse(is_legal_entry_state("day1"))
        self.assertEqual(
            check_html_entry_contract(
                {"game/index.html": ONE_CLICK_HTML, "game/src/main.js": GOOD_JS},
                strict_exact_state=True,
            ),
            [],
        )
        suffix_html = ONE_CLICK_HTML.replace(
            'data-game-state="playing"', 'data-game-state="playing:day1"')
        suffix_js = GOOD_JS.replace("'won'", "'won:end'")
        errors_legacy = check_html_entry_contract(
            {"game/index.html": suffix_html, "game/src/main.js": suffix_js})
        errors_strict = check_html_entry_contract(
            {"game/index.html": suffix_html, "game/src/main.js": suffix_js},
            strict_exact_state=True,
        )
        self.assertTrue(errors_strict)
        self.assertTrue(any(":后缀" in e or "后缀" in e for e in errors_strict))
        self.assertNotIn("终局", "".join(errors_legacy))

    def test_anti_cheat_direct_terminal_shortcut(self) -> None:
        cheat_js = (
            "const btn = document.querySelector('[data-testid=\"game-start\"]');\n"
            "const st = document.querySelector('[data-testid=\"game-state\"]');\n"
            "btn.addEventListener('click', () => { st.dataset.gameState = 'won'; });\n"
        )
        relaxed = check_html_entry_contract(
            {"game/index.html": ONE_CLICK_HTML, "game/src/main.js": cheat_js},
            strict_exact_state=True)
        self.assertEqual(relaxed, [])
        strict = check_html_entry_contract(
            {"game/index.html": ONE_CLICK_HTML, "game/src/main.js": cheat_js},
            strict_exact_state=True, strict_anti_cheat=True)
        self.assertTrue(any("空壳" in e or "造假" in e for e in strict), strict)

    def test_godot_entry_strict_and_anti_cheat(self) -> None:
        good_gd = (
            "extends Node2D\n"
            'var se_state: String = "playing"\n'
            "func se_drive(action: String) -> void:\n"
            '\tif action == "finish":\n'
            '\t\tse_state = "won"\n'
        )
        self.assertEqual(
            check_godot_entry_contract({"game/src/main.gd": good_gd},
                                       strict_exact_state=True, strict_anti_cheat=True),
            [],
        )
        suffix_gd = good_gd.replace('"playing"', '"playing:day1"').replace('"won"', '"won:end"')
        errors = check_godot_entry_contract({"game/src/main.gd": suffix_gd},
                                            strict_exact_state=True)
        self.assertTrue(errors)
        cheat_gd = (
            "extends Node2D\n"
            'var se_state: String = "playing"\n'
            "func se_drive(action: String) -> void:\n"
            '\tse_state = "won"\n'
        )
        cheat = check_godot_entry_contract({"game/src/main.gd": cheat_gd},
                                           strict_exact_state=True, strict_anti_cheat=True)
        self.assertTrue(any("空壳" in e or "造假" in e for e in cheat), cheat)


class MatcherRegistryAndVerdictOwnerT4Test(unittest.TestCase):
    def test_register_check_matcher_priority_and_callable(self) -> None:
        kind = "T4CUSTOM"
        try:
            self.assertIsNone(resolve_check_id(kind, "自定义数值阈值要求"))
            entry = register_check_matcher(
                kind, "T4CUSTOM.NUMERIC", re.compile(r"自定义数值阈值"), priority=50)
            self.assertEqual(entry["check_id"], "T4CUSTOM.NUMERIC")
            register_check_matcher(
                kind, "T4CUSTOM.CALLABLE",
                lambda text: "可调用" in text and "匹配" in text, priority=10)
            self.assertEqual(resolve_check_id(kind, "自定义数值阈值要求"), "T4CUSTOM.NUMERIC")
            self.assertEqual(resolve_check_id(kind, "可调用 的 匹配 项"), "T4CUSTOM.CALLABLE")
            self.assertIsNone(resolve_check_id(kind, "无关描述"))
            listed = list_check_matchers(kind)
            self.assertEqual([e["check_id"] for e in listed],
                             ["T4CUSTOM.CALLABLE", "T4CUSTOM.NUMERIC"])
            self.assertTrue(any(e["check_id"] == "AUD.DURATION"
                                for e in list_check_matchers("AUD")))
            # 新 priority 更小的注册者优先于旧的内置/自定义匹配。
            register_check_matcher(kind, "T4CUSTOM.OVERRIDE", r"阈值", priority=1)
            self.assertEqual(resolve_check_id(kind, "自定义数值阈值要求"), "T4CUSTOM.OVERRIDE")
        finally:
            ac._CHECK_MATCHER_REGISTRY.pop(kind, None)

    def _contract(self):
        return compile_contract(
            [{"task_id": "AUD-001", "req_id": "AUD-001", "kind": "AUD"}],
            {"AUD-001": SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC1] [HARD] 环境音必须可解码 16-bit PCM WAV。",
                "[AUD-001-AC2] [TARGET range=2~4] 单次循环时长为 3 秒。",
                "[AUD-001-AC3] [ADVISORY] 可增加淡出尾音。",
                "[AUD-001-AC4] [HARD] 环境音应传递轻松氛围。",
            ])},
            {"check_config_sha256": "d" * 64},
            {"files": {}},
            handoff_version="v1",
        )

    def test_verdict_owner_compiled_and_inferred_for_legacy_dicts(self) -> None:
        contract = self._contract()
        items = {item["ac_id"]: item for item in contract["tasks"]["AUD-001"]}
        self.assertEqual(items["AUD-001-AC1"]["verdict_owner"], "deterministic")
        self.assertEqual(items["AUD-001-AC3"]["verdict_owner"], "qa_rubric")
        self.assertEqual(items["AUD-001-AC4"]["verdict_owner"], "qa_rubric")
        legacy_det = {"ac_id": "L1", "strength": "HARD", "check_type": "deterministic",
                      "check_id": "AUD.DECODE", "uncompiled": False}
        legacy_qa = {"ac_id": "L2", "strength": "HARD", "check_type": "qa_rubric",
                     "check_id": None, "uncompiled": True}
        legacy_target = {"ac_id": "L3", "strength": "TARGET", "check_type": "deterministic",
                         "thresholds": {"min": 2, "max": 4}, "uncompiled": False}
        self.assertEqual(item_verdict_owner(legacy_det), "deterministic")
        self.assertEqual(item_verdict_owner(legacy_qa), "qa_rubric")
        self.assertEqual(item_verdict_owner(legacy_target), "deterministic")

    def test_deterministic_override_never_touches_qa_rubric(self) -> None:
        contract = self._contract()
        items = contract["tasks"]["AUD-001"]
        evidence = {
            "checks": [{"check_id": "AUD.DECODE", "ac_id": "AUD-001-AC1",
                        "result": "PASS", "evidence": "decoder wav ok"}],
            "measurements": {"AUD-001-AC2": 3.0},
            "replays": {},
        }
        evaluation = evaluate_contract_items(items, evidence)
        by_ac = {v["ac_id"]: v for v in evaluation["verdicts"]}
        self.assertEqual(by_ac["AUD-001-AC1"]["verdict_owner"], "deterministic")
        self.assertEqual(by_ac["AUD-001-AC1"]["status"], "PASS")
        self.assertEqual(by_ac["AUD-001-AC2"]["status"], "PASS")
        self.assertEqual(by_ac["AUD-001-AC4"]["verdict_owner"], "qa_rubric")
        self.assertEqual(by_ac["AUD-001-AC4"]["status"], "UNCOMPILED")
        # QA 对语义条款判 FAIL 不会被任何确定性证据覆盖。
        qa_fail_qa = VerifyFinding(ac_id="AUD-001-AC4", result="FAIL",
                                   evidence="氛围描述过于紧张", fix_hint="调整描述")
        qa_fail_det = VerifyFinding(ac_id="AUD-001-AC1", result="FAIL",
                                    evidence="decoder wav ok 但我不认可实现方式", fix_hint="x")
        result = apply_contract_strength(
            items, [qa_fail_det, qa_fail_qa], "FAIL", evidence)
        self.assertEqual(result["decision"], "FAIL")
        overridden = {o["ac_id"] for o in result["deterministic_overrides"]}
        self.assertEqual(overridden, {"AUD-001-AC1"})
        ac4 = next(v for v in result["verdicts"] if v["ac_id"] == "AUD-001-AC4")
        self.assertIn("FAIL", ac4["qa_results"])

    def test_review_messages_mark_deterministic_pass_and_skip_refute(self) -> None:
        contract = self._contract()
        items = contract["tasks"]["AUD-001"]
        task = TaskRecord(task_id="AUD-001", title="音频", kind=TaskKind.AUD, req_id="AUD-001",
                          dev_stage="DEV_STAGE_2", role="ROLE_AUD_DEV", priority="P0",
                          depends_on=[], writable_paths=["game/assets/audio/"])
        with tempfile.TemporaryDirectory(prefix="l2_mark_") as tmp:
            work = Path(tmp)
            rel = "game/assets/audio/loop.wav.txt"
            (work / rel).parent.mkdir(parents=True)
            (work / rel).write_text("decoder wav ok\n", encoding="utf-8")
            ctx = {
                "requirement": {"req_id": "AUD-001"},
                "acceptance_criteria": [{"ac_id": "AUD-001-AC1",
                                         "text": "[AUD-001-AC1] 可解码 WAV"}],
                "acceptance_items": items,
                "acceptance_contract_version": 1,
                "acceptance_contract_sha256": "c" * 64,
                "output_contract": {
                    "required_files": [], "required_tests": [],
                    "runtime_entry_files": [], "key_files": [],
                },
            }
            l1_report = Level1Report(
                passed=True, failed_checks=[], manual_required=[],
                details={"contract_evidence": {
                    "checks": [{"check_id": "AUD.DECODE", "ac_id": "AUD-001-AC1",
                                "result": "PASS", "evidence": "decoder wav ok"}],
                    "measurements": {},
                }},
            )
            messages = build_l2_review_messages(
                task, ctx, l1_report, work, [rel], candidate_files=[rel])
            payload = json.loads(messages[1]["content"])
            by_ac = {it["ac_id"]: it for it in payload["acceptance_items"]}
            self.assertEqual(by_ac["AUD-001-AC1"].get("qa_marker"),
                             "[已由确定性门验真 PASS，禁止就实现方式/口径再判 FAIL，仅允许举证明确作弊或与契约直接矛盾]")
            self.assertEqual(by_ac["AUD-001-AC2"].get("qa_marker"), None)
            # AC2 有 measurement 证据 → 确定性 PASS 标注
            l1_report2 = Level1Report(
                passed=True, failed_checks=[], manual_required=[],
                details={"contract_evidence": {
                    "checks": [{"check_id": "AUD.DECODE", "ac_id": "AUD-001-AC1",
                                "result": "PASS", "evidence": "decoder wav ok"}],
                    "measurements": {"AUD-001-AC2": 3.0},
                }},
            )
            messages2 = build_l2_review_messages(
                task, dict(ctx), l1_report2, work, [rel], candidate_files=[rel])
            payload2 = json.loads(messages2[1]["content"])
            by_ac2 = {it["ac_id"]: it for it in payload2["acceptance_items"]}
            self.assertEqual(by_ac2["AUD-001-AC2"].get("qa_marker"),
                             "[已由确定性门验真 PASS，禁止就实现方式/口径再判 FAIL，仅允许举证明确作弊或与契约直接矛盾]")
            self.assertIn("AUD-001-AC2", payload2.get("deterministic_verified_acs", []))
            self.assertIn("已由确定性门验真", messages2[0]["content"])

        # 结构化 verdict AC 不走 _refute_sys_contract_claim 过渡兜底。
        finding = VerifyFinding(
            ac_id="AUD-001-AC2", result="FAIL",
            evidence="单次循环时长 3 秒不满足要求，因为实现用了文件缓存而非实时解码。",
            fix_hint="改为实时解码")
        reviewed, discarded, _notes = _apply_grounding_review(
            [finding], excerpts=[], changed_files=[],
            task_kind=TaskKind.AUD, structured_verdict_acs={"AUD-001-AC2"})
        self.assertEqual(len(discarded), 0)
        self.assertEqual(reviewed[0].result, "FAIL")


class StructuredLocalizationT4Test(unittest.TestCase):
    def test_sys_l1_replay_writes_target_files_and_repair_consumes_them(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sys_l1_targets_") as tmp:
            root = Path(tmp)
            from orchestrator.engine import OrchestratorEngine

            engine = OrchestratorEngine(
                {"state_root": str(root / "st"), "workspace_root": str(root / "ws")},
                base_dir=ROOT, force_mock=True)
            engine.load_project(ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0")
            session = engine.get_session("xiyou-nverguo")
            bundle = engine._get_bundle(session)
            sys_task = next(t for t in session.tasks.values() if t.kind == TaskKind.SYS)
            work = root / "work"
            rel_sys = f"game/src/systems/{sys_task.req_id.lower()}/{sys_task.req_id.lower()}_system.json"
            rel_other = "game/src/main.js"
            for rel, text in ((rel_sys, '{"transitions": []}\n'), (rel_other, "export const ok = 1;\n")):
                (work / rel).parent.mkdir(parents=True, exist_ok=True)
                (work / rel).write_text(text, encoding="utf-8")
            manifest = ArtifactManifest(
                task_id=sys_task.task_id, attempt=1,
                files=[ArtifactFile(path=rel, sha256=compute_file_sha256(work / rel))
                       for rel in (rel_sys, rel_other)])
            fake_ev = {"run_mode": "REAL", "per_scenario_results": [{"scenario_id": "S1", "passed": False}],
                       "errors": ["S1 failed"], "scenario_bundle_sha256": "x" * 64}
            with (
                patch.object(l1, "load_scenarios_from_dir", return_value=[]),
                patch.object(l1, "run_scenarios_replay_with_evidence",
                             return_value=(False, ["S1: 回放失败（expected 3 got 0）"], fake_ev)),
            ):
                rep = run_level1_checks(session, bundle, sys_task, manifest, work,
                                        [rel_sys, rel_other], is_mock_mode=True)
            sys_rep = rep.details.get("sys_replay", {})
            self.assertEqual(sys_rep.get("target_files"), [rel_sys])
            self.assertIn(rel_sys, "\n".join(rep.failed_checks))
            rec = next(r for r in rep.check_records if r.check_id == "SYS.SCENARIO.REPLAY")
            self.assertEqual(rec.evidence.get("target_files"), [rel_sys])

            checks = [{
                "check_id": "SYS.L1.v1", "result": "FAIL", "detail": "共享编排 L1 确定性检查未通过",
                "evidence": rep.model_dump(mode="json"),
            }]
            files = [{"path": rel, "sha256": compute_file_sha256(work / rel)}
                     for rel in (rel_sys, rel_other)]
            out = localize_repair_scope(files, checks, [])
            self.assertIsNone(out["stop_reason"])
            self.assertEqual(out["authorized_files"], [rel_sys])
            self.assertEqual(out["failed_checks"][0]["files"], [rel_sys])

            # 结构化定位指向未知文件时不回退文本匹配，显式 not_localized。
            bad_checks = [{
                "check_id": "SYS.L1.v1", "result": "FAIL", "detail": "失败",
                "evidence": {"details": {"sys_replay": {
                    "target_files": ["game/src/systems/ghost/ghost.js"]}}},
            }]
            out2 = localize_repair_scope(files, bad_checks, [])
            self.assertEqual(out2["stop_reason"], "not_localized")
            self.assertEqual(out2["authorized_files"], [])
            self.assertEqual(
                out2["unmatched_checks"][0]["structured_target_files"],
                ["game/src/systems/ghost/ghost.js"],
            )


if __name__ == "__main__":
    unittest.main()

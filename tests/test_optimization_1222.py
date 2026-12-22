import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:  # run_state/ 为远端 665a5a5 本地脚本，仓库未随提交携带（缺失时跳过 3 项依赖用例）
    from run_state.run_fullchain_godot import WaveFailures, released
except ModuleNotFoundError:  # pragma: no cover - depends on local run_state checkout
    WaveFailures = None  # type: ignore[assignment]
    released = None  # type: ignore[assignment]
from se_contracts import level2_qa as qa
from se_contracts.contract_validator import validate_handoff_for_execution
from se_contracts.hashing import stable_json_sha256
from se_contracts.release_plan import build_acceptance_basis, runtime_task
from se_contracts.schemas import OrchestratorError
from orchestrator.contract_validator import validate_handoff_bundle
from execution_plane.server import _build_local_session_from_bundle
from tests.test_acceptance_basis import FIXTURE
from tests.test_step4_semantic_fix import _drive_to_step3_done, _make_engine
from tests import test_l2_l3_model_resilience as resilience


class OptimizationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    @unittest.skipUnless(WaveFailures is not None, "run_state 本地脚本未随仓库提交")
    def test_wave(self):
        waves = WaveFailures()
        code = "E8_L2_QA_MODEL_FAILED"
        for number, group in [(1, "A"), (1, "A"), (2, "B"), (3, "A")]:
            self.assertFalse(waves.record(number, group, code))
        self.assertTrue(waves.record(4, "A", code))
        self.assertEqual(waves.counts, {code: 4})

    @unittest.skipUnless(WaveFailures is not None, "run_state 本地脚本未随仓库提交")
    def test_machine_delivery(self):
        waves = WaveFailures()
        delivery = dict(status="DELIVERED", total_submission="pending_machine_failure",
                        total_last_machine_failure=dict(code="E8_L2_QA_MODEL_FAILED"))
        self.assertIs(waves.machine_failure(1, "INTEG", delivery), False)
        self.assertIs(waves.machine_failure(2, "INTEG", delivery), True)
        delivery["total_submission"] = "submitted"
        self.assertIsNone(waves.machine_failure(3, "INTEG", delivery))

    @unittest.skipUnless(released is not None, "run_state 本地脚本未随仓库提交")
    def test_release(self):
        head = dict(head_commit="commit", head_tree="tree")
        receipt = dict(head, release_tag="release/v1", qa_final_sha256="digest")
        final = dict(state="RELEASED", final_delivery=dict(receipt, release_receipt=receipt),
                     qa_final=dict(head, passed=True, verification_mode="real", release_eligible=True))
        self.assertFalse(released({"exit": 0}))
        self.assertTrue(released(final))
        final["qa_final"]["verification_mode"] = "mock"
        self.assertFalse(released(final))
        final["qa_final"]["verification_mode"] = "real"
        receipt["head_tree"] = "stale"
        self.assertFalse(released(final))

    def test_budget(self):
        for name in ("a.js", "b.js"):
            (self.root / name).write_text("x" * 100)
        excerpts, _ = qa.collect_artifact_excerpts(self.root, ["a.js", "b.js"],
                                                  max_total_chars=40, bind_source=True)
        self.assertEqual([x["excerpt_chars"] for x in excerpts], [20, 20])
        self.assertEqual(sum(len(x["content"]) for x in excerpts), 40)

    def test_format(self):
        case = resilience.TestL2QAModelResilience()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.ctx["acceptance_criteria"].append(dict(ac_id="SYS-001-AC2", text="second"))
        content = json.dumps(dict(decision="PASS", findings=[
            dict(ac_id="SYS-001-AC1", result="PASS", evidence="first evidence")]))
        with patch.object(qa, "_call_l2_qa_model", return_value=(
                {"choices": [{"message": {"content": content}}]}, 1)) as request:
            with self.assertRaises(OrchestratorError) as err:
                qa.run_level2_qa(case.task, case.ctx, case.l1, case.bundle, case.workdir,
                                 changed_files=[case.sys_rel], is_mock_mode=False,
                                 qa_config=case._qa_config(max_tokens=26000))
        self.assertEqual(err.exception.code, "ERR_L2_QA_MODEL_FAILED")
        self.assertEqual(err.exception.details["verdict"], "NO_VERDICT")
        self.assertEqual(request.call_count, 3)
        for call in request.call_args_list[1:]:
            self.assertEqual(call.kwargs["max_tokens"], 26000)
            messages = call.kwargs["messages"]
            self.assertEqual(len(messages), 1)
            self.assertNotIn("artifact_excerpts", str(messages))
            self.assertIn("SYS-001-AC2", str(messages))
            self.assertIn("first evidence", str(messages))

    def test_repair_cannot_reverse_failure(self):
        case = resilience.TestL2QAModelResilience()
        case.setUp()
        self.addCleanup(case.doCleanups)

        def response(decision, ac):
            payload = dict(decision=decision, findings=[dict(ac_id=ac, result=decision, evidence="observed")])
            return {"choices": [{"message": {"content": json.dumps(payload)}}]}, 1

        rejected = response("FAIL", "OTHER")
        passed = response("PASS", "SYS-001-AC1")
        with patch.object(qa, "_call_l2_qa_model", side_effect=[rejected, passed, passed]):
            with self.assertRaises(OrchestratorError) as err:
                qa.run_level2_qa(case.task, case.ctx, case.l1, case.bundle, case.workdir,
                                 changed_files=[case.sys_rel], is_mock_mode=False,
                                 qa_config=case._qa_config())
        self.assertEqual(err.exception.details["verdict"], "NO_VERDICT")

    def test_mirror(self):
        bundle = validate_handoff_for_execution(FIXTURE)
        for engine in ("godot4-2d", "html5-web"):
            from se_contracts.integ_runtime_contract import build_runtime_integration_task
            task = runtime_task(["SYS-001"], engine=engine)
            self.assertEqual(build_runtime_integration_task(["SYS-001"], engine=engine).writable_paths,
                             task.writable_paths)
            session = SimpleNamespace(tasks={task.task_id: task}, canonical_sha256="a" * 64,
                                      tech_profile=SimpleNamespace(engine_plugin_id=engine))
            basis = build_acceptance_basis(session, {"g": {"task_ids": [task.task_id]}})
            digest = basis["task_acceptance"]["tasks"][0]["writable_paths_sha256"]
            for owner in ("execution", "orchestrator"):
                mirror = _build_local_session_from_bundle(
                    bundle, FIXTURE, {"integration_owner": owner}, engine_plugin_id=engine)
                paths = mirror.tasks[task.task_id].writable_paths
                self.assertEqual(stable_json_sha256(sorted(paths)), digest, (engine, owner))

    def audit(self):
        engine = _make_engine(self.root)
        session = _drive_to_step3_done(engine, "symbol-test")
        from deliberation.step3_tree_fill import tree_reduce
        drafts = [d for sf in session.step3.system_fills.values() for d in sf.common_deliverables]
        drafts.extend(d for wf in session.step3.world_fills.values() for d in wf.deliverables)
        for disc in ("art", "audio"):
            item = next(d for d in drafts if d.discipline == disc)
            item.linked_state_ids = ["ST_NEW"] * 2
            item.trigger_event_ids = ["EVT_NEW"] * 2
        tree_reduce(session.boundary, session.step2.frozen_skeleton, session.step3)
        engine._save_session(session)
        _, report = engine.step4_run_audit(session.project_id)
        self.assertEqual(sorted(i.symbol for i in report.issues if i.symbol), ["EVT_NEW", "ST_NEW"])
        return engine, session.project_id

    def test_fix(self):
        engine, pid = self.audit()
        engine.step4_run_audit(pid)
        with patch.object(engine, "_apply_step4_semantic_fix") as semantic:
            session, report = engine.step4_auto_fix(pid)
        semantic.assert_not_called()
        self.assertTrue(report.passed)
        systems = session.step3.reduced_requirements["system"]["stage_deliverables"]
        for key, symbol in [("exposed_state_ids", "ST_NEW"), ("emitted_event_ids", "EVT_NEW")]:
            self.assertEqual(sum(x["id"] == symbol for s in systems for x in s[key]), 1)

    def test_no_implicit_waiver(self):
        engine, pid = self.audit()
        engine.step4_run_audit(pid)
        _, path, _ = engine.step5_freeze_handoff(pid, approved_by="director")
        self.assertFalse((path / "step4_waivers.json").exists())
        with self.assertRaises(OrchestratorError):
            validate_handoff_for_execution(path)

    def test_waiver(self):
        engine, pid = self.audit()
        engine.step4_run_audit(pid)
        _, path, _ = engine.step5_freeze_handoff(pid, approved_by="director", note="[WAIVE_STEP4_SYMBOLS]")
        bundle = validate_handoff_for_execution(path)
        result = validate_handoff_bundle(bundle)
        self.assertEqual(sum("STEP4_WAIVER" in w for w in result.warnings), 2)
        bundle.manifest.interceptors_passed.system_no_how_blacklist_clean = False
        with self.assertRaises(OrchestratorError):
            validate_handoff_bundle(bundle)
        bundle.manifest.interceptors_passed.system_no_how_blacklist_clean = True
        bundle.art_requirements.stage_deliverables[0].linked_state_ids.append("ST_OTHER")
        with self.assertRaises(OrchestratorError):
            validate_handoff_bundle(bundle)
        (path / "step4_waivers.json").write_text("{}")
        with self.assertRaises(OrchestratorError):
            validate_handoff_for_execution(path)


class IntegDeclarationExistenceTests(unittest.TestCase):
    """声明加载门只要求真实存在的声明（2026-12-22 batch2 SYS-002 实证）。

    handoff system_requirements 含 SYS-001 与 SYS-002，但只有 SYS-001
    有声明文件合流；旧门按 req_ids 推导全部声明并要求加载，含不存在的
    sys-002，INTEG 永远无法通过。修复后按总工程真实 *_system.json
    清单过滤，豁免留 warnings；声明存在但未加载仍必须拒（负例）。
    """

    SYS001 = "game/src/systems/sys-001/sys-001_system.json"
    SYS002 = "game/src/systems/sys-002/sys-002_system.json"

    def _package(self, load_ids):
        loads = "".join(
            f"const s{i} = JSON.parse(readFileSync(new URL("
            f"'../../src/systems/sys-00{i}/sys-00{i}_system.json', "
            f"import.meta.url), 'utf8'));\n" for i in load_ids)
        main_js = (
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
        index_html = (
            '<!doctype html><html><body>'
            '<button data-testid="game-start" type="button">开始</button>'
            '<output data-testid="game-state" data-game-state="playing"></output>'
            '<script type="module" src="./src/main.js"></script>'
            '</body></html>'
        )
        return [
            {"path": "game/src/main.js", "text": main_js},
            {"path": "game/index.html", "text": index_html},
            {"path": "game/tests/integration/runtime_integration.test.mjs",
             "text": "import { readFileSync } from 'node:fs';\n" + loads},
            {"path": "game/tests/integration/main_dom_smoke.test.mjs",
             "text": "console.log('ok');\n"},
        ]

    def test_missing_declaration_exempted_with_warning(self):
        from execution_plane.integ_runtime import static_violations
        warnings = []
        violations = static_violations(
            self._package([1]),
            system_declarations=[self.SYS001, self.SYS002],
            existing_paths=[self.SYS001], warnings=warnings)
        self.assertEqual(violations, [])
        self.assertTrue(any(self.SYS002 in w for w in warnings), warnings)

    def test_existing_but_not_loaded_still_rejected(self):
        # 负例防误放行：sys-002 真实存在但未加载，必须整包拒绝。
        from execution_plane.integ_runtime import static_violations
        warnings = []
        violations = static_violations(
            self._package([1]),
            system_declarations=[self.SYS001, self.SYS002],
            existing_paths=[self.SYS001, self.SYS002], warnings=warnings)
        self.assertTrue(any("未加载真实系统声明" in v and self.SYS002 in v
                            for v in violations), violations)
        self.assertEqual(warnings, [])

    def test_unknown_inventory_fails_closed(self):
        # existing_paths=None（清单不可知）不豁免：保持旧口径全要求，
        # 绝不能把「不知道」当「不存在」。
        from execution_plane.integ_runtime import static_violations
        violations = static_violations(
            self._package([1]),
            system_declarations=[self.SYS001, self.SYS002])
        self.assertTrue(any("未加载真实系统声明" in v and self.SYS002 in v
                            for v in violations), violations)

    def test_no_existing_declarations_and_embedded_still_rejected(self):
        from execution_plane.integ_runtime import static_violations
        warnings = []
        violations = static_violations(
            self._package([]),
            system_declarations=[self.SYS001, self.SYS002],
            existing_paths=[], warnings=warnings)
        self.assertEqual(violations, [])
        self.assertEqual(len(warnings), 2)
        fake = self._package([])
        fake[2] = {"path": fake[2]["path"], "text":
                   "const d = { transitions: [{ id: 'T1', "
                   "on_input: 'IN_X' }] };\n"}
        violations = static_violations(
            fake, system_declarations=[self.SYS001, self.SYS002],
            existing_paths=[], warnings=[])
        self.assertTrue(any("内嵌自造系统声明" in v for v in violations),
                        violations)

    def test_system_declarations_for_filters_by_existing(self):
        from execution_plane.integ_runtime import system_declarations_for
        bundle = SimpleNamespace(system_requirements=SimpleNamespace(
            stage_deliverables=[SimpleNamespace(req_id="SYS-001"),
                                SimpleNamespace(req_id="SYS-002")]))
        self.assertEqual(system_declarations_for(bundle=bundle),
                         [self.SYS001, self.SYS002])
        self.assertEqual(
            system_declarations_for(bundle=bundle,
                                    existing_paths=[self.SYS001]),
            [self.SYS001])

    def test_existing_system_declarations_inventory(self):
        from execution_plane.integ_runtime import existing_system_declarations
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(existing_system_declarations(root / "nope"))
            self.assertIsNone(existing_system_declarations(root))  # 无 game/
            decl = root / self.SYS001
            decl.parent.mkdir(parents=True)
            decl.write_text("{}", encoding="utf-8")
            self.assertEqual(existing_system_declarations(root), [self.SYS001])

    def test_l2_grounding_uses_existing_declarations(self):
        # L2 QA 门（E8_L2_QA_FAILED 出处）同口径：workdir 合流树只有
        # sys-001 声明时不要求加载 sys-002 并留 warnings；sys-002 一旦
        # 真实存在而未加载，立即恢复拒绝。
        from execution_plane import integ_runtime
        from se_contracts.level2_qa import evaluate_l2_contract_grounding
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            for entry in self._package([1]):
                target = workdir / entry["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(entry["text"], encoding="utf-8")
            decl = workdir / self.SYS001
            decl.parent.mkdir(parents=True, exist_ok=True)
            decl.write_text('{"transitions": []}', encoding="utf-8")
            bundle = SimpleNamespace(
                system_requirements=SimpleNamespace(stage_deliverables=[
                    SimpleNamespace(req_id="SYS-001"),
                    SimpleNamespace(req_id="SYS-002")]),
                gdd_index=SimpleNamespace(modules=[]))
            ctx = {"acceptance_criteria": [
                {"ac_id": "INTEG-RUNTIME-AC1", "text": "运行时联调。"}]}
            integ_runtime.enrich_context(ctx, None, bundle)
            task = integ_runtime.build_task(["SYS-001", "SYS-002"])
            files = [e["path"] for e in self._package([1])]
            gate = evaluate_l2_contract_grounding(task, ctx, workdir, files)
            self.assertEqual(
                gate["precheck"]["runtime_static_violations"], [], gate)
            self.assertTrue(any(
                self.SYS002 in w
                for w in gate["precheck"]["runtime_static_warnings"]), gate)
            decl2 = workdir / self.SYS002
            decl2.parent.mkdir(parents=True, exist_ok=True)
            decl2.write_text('{"transitions": []}', encoding="utf-8")
            gate = evaluate_l2_contract_grounding(task, ctx, workdir, files)
            self.assertTrue(any(
                "未加载真实系统声明" in v and self.SYS002 in v
                for v in gate["precheck"]["runtime_static_violations"]), gate)


class KeyFileExcerptBudgetTests(unittest.TestCase):
    """L2 QA 摘录预算：关键文件优先全量，剩余均分非关键（2026-12-22）。

    opt_wave7-15 实证：O1b 按文件数均分总预算后，关键入口
    game/src/main.gd（9166–9354 字节）被均分上限截断，INTEG 两波被
    L2 QA 以无法核验拒绝。修复后关键文件按单文件硬上限（契约口径
    24K）优先全量摘录，剩余预算均分非关键文件，总预算不变；
    关键文件超硬上限仍标 truncated（防误放行），且
    key_file_excerpt_status 与实际摘录一致。
    """

    KEY = "game/src/main.gd"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def _write(self, rel, size):
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x" * size, encoding="utf-8")
        return rel

    def _package(self, key_size, small_count=20, small_size=2000):
        names = [self._write(self.KEY, key_size)]
        names += [self._write(f"game/src/mod{i:02d}.gd", small_size)
                  for i in range(small_count)]
        return names

    def _ctx(self, required):
        return {"acceptance_criteria": [],
                "output_contract": {"required_files": list(required)}}

    def _grounding(self, ctx, names, excerpts):
        task = SimpleNamespace(task_id="M01", kind="PROG", req_id=None)
        return qa.evaluate_l2_contract_grounding(
            task, ctx, self.root, names, excerpts=excerpts)

    def test_large_key_file_full_with_many_small_files(self):
        names = self._package(9354)
        ctx = self._ctx([self.KEY])
        budget = qa._l2_excerpt_budget(ctx, self.root, names)
        self.assertEqual(budget["max_chars_per_file"], 24000)
        self.assertEqual(budget["max_total_chars"], 90000)
        self.assertEqual(budget["priority_paths"][0], self.KEY)
        excerpts, _ = qa.collect_artifact_excerpts(self.root, names, **budget)
        by_path = {e["path"]: e for e in excerpts}
        key = by_path[self.KEY]
        # 均分口径下上限只有 90000//21≈4285，关键入口必然被截；修复后全量。
        self.assertFalse(key["truncated"])
        self.assertEqual(len(key["content"]), 9354)
        self.assertEqual(key["excerpt_chars"], 9354)
        self.assertLessEqual(sum(len(e["content"]) for e in excerpts), 90000)
        gate = self._grounding(ctx, names, excerpts)
        status = {s["path"]: s for s in gate["key_file_excerpt_status"]}
        self.assertFalse(status[self.KEY]["truncated"])
        self.assertEqual(status[self.KEY]["excerpt_chars"], 9354)
        self.assertEqual(gate["precheck"]["truncated_key_files"], [])
        self.assertEqual(gate["violations"], [])
        # 总预算收紧时：关键文件仍全量，剩余 20000-9354=10646 均分 20 个小文件。
        tight, _ = qa.collect_artifact_excerpts(
            self.root, names, max_chars_per_file=24000,
            max_total_chars=20000, priority_paths=[self.KEY])
        tight_by_path = {e["path"]: e for e in tight}
        self.assertFalse(tight_by_path[self.KEY]["truncated"])
        self.assertEqual(len(tight_by_path[self.KEY]["content"]), 9354)
        small_chars = [len(e["content"]) for p, e in tight_by_path.items()
                       if p != self.KEY]
        self.assertTrue(all(c in (532, 533) for c in small_chars), small_chars)
        self.assertEqual(sum(len(e["content"]) for e in tight), 20000)

    def test_key_file_over_hard_cap_still_truncated(self):
        # 防误放行：关键文件 30000 > 单文件硬上限 24000，必须标截断并被门拒绝，
        # 不能因为优先分配就当作完整可见。
        names = self._package(30000)
        ctx = self._ctx([self.KEY])
        excerpts, _ = qa.collect_artifact_excerpts(
            self.root, names, **qa._l2_excerpt_budget(ctx, self.root, names))
        by_path = {e["path"]: e for e in excerpts}
        key = by_path[self.KEY]
        self.assertTrue(key["truncated"])
        self.assertEqual(len(key["content"]), 24000)
        self.assertEqual(key["excerpt_limit"], 24000)
        self.assertLessEqual(sum(len(e["content"]) for e in excerpts), 90000)
        gate = self._grounding(ctx, names, excerpts)
        status = {s["path"]: s for s in gate["key_file_excerpt_status"]}
        self.assertTrue(status[self.KEY]["truncated"])
        self.assertEqual(status[self.KEY]["excerpt_chars"], 24000)
        self.assertEqual(gate["precheck"]["truncated_key_files"], [self.KEY])
        self.assertTrue(any(self.KEY in v and "截断" in v
                            for v in gate["violations"]), gate["violations"])

    def test_entry_file_prioritized_even_if_not_required(self):
        # 入口文件没列进 required_files 也要优先：预算与 grounding
        # 的 runtime_entry_files 认同一批入口名。
        names = self._package(9354)
        ctx = self._ctx([])
        budget = qa._l2_excerpt_budget(ctx, self.root, names)
        self.assertEqual(budget["priority_paths"], [self.KEY])
        excerpts, _ = qa.collect_artifact_excerpts(self.root, names, **budget)
        key = {e["path"]: e for e in excerpts}[self.KEY]
        self.assertFalse(key["truncated"])
        self.assertEqual(len(key["content"]), 9354)
        gate = self._grounding(ctx, names, excerpts)
        self.assertEqual(gate["runtime_entry_files"], [self.KEY])
        status = {s["path"]: s for s in gate["key_file_excerpt_status"]}
        self.assertFalse(status[self.KEY]["truncated"])

    def test_later_key_file_truncated_when_total_budget_exhausted(self):
        # 多个关键文件合计超总预算：靠前的全量，靠后的如实标截断，不误放行。
        first = self._write("game/src/key_a.gd", 20000)
        second = self._write("game/src/key_b.gd", 20000)
        small = self._write("game/src/small.gd", 100)
        excerpts, _ = qa.collect_artifact_excerpts(
            self.root, [first, second, small], max_chars_per_file=24000,
            max_total_chars=30000, priority_paths=[first, second])
        by_path = {e["path"]: e for e in excerpts}
        self.assertFalse(by_path[first]["truncated"])
        self.assertEqual(len(by_path[first]["content"]), 20000)
        self.assertTrue(by_path[second]["truncated"])
        self.assertEqual(len(by_path[second]["content"]), 10000)
        self.assertEqual(sum(len(e["content"]) for e in excerpts), 30000)

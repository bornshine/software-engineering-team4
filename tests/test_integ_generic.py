"""联调 AC 参数化 + 通用阻塞修复（Godot 全链路子任务 B）。

覆盖：AC/提示按实际 SYS/NAR 推导、无 SYS 不编造、Godot 写域/静态门、
无 SYS 时 QA-FINAL 场景回放不适用、场景 approved-by-plan 绑定、
机器失败有界重触发、release_plan 计划校验兼容。
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest

from execution_plane.integ_runtime import (
    GODOT_REQUIRED_FILES,
    GODOT_WRITE_SCOPE,
    WRITE_SCOPE,
    acceptance_criteria_for,
    build_task,
    collect_reference,
    enrich_context,
    group_entry,
    integ_params,
    produce_rules_for,
    review_note_for,
    scope_override_for,
    static_violations,
    system_declarations_for,
    write_scope_for,
)
from execution_plane.release_evidence import build_candidate_receipt
from execution_plane.total_merger import TotalMerger, scenario_replay_outcomes
from execution_plane.total_verify import head_tree, main_head, run_git
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.integration import IntegrationError
from se_contracts.release_plan import (
    GODOT_RUNTIME_SCOPE,
    publish_plan,
    runtime_scope_for,
    runtime_task,
    scenario_approval_binding,
    validate_published_plan,
)
from se_contracts.schemas import TaskKind, TaskRecord

XIYOU_NEEDLES = ("隐瞒", "破咒", "疑心", "EVT_DRINK_RIVER_WATER", "sys-001", "sys-002")


def _bundle(sys_ids=(), nar_ids=()):
    def table(ids):
        return NS(stage_deliverables=[NS(req_id=i) for i in ids])
    return NS(
        system_requirements=table(sys_ids),
        narrative_requirements=table(nar_ids),
        art_requirements=table(()),
        audio_requirements=table(()),
        gdd_index=NS(modules=[NS(gdd_id="GDD-M01")]),
    )


def _session(engine="html5-web", events=()):
    return NS(
        tech_profile=NS(engine_plugin_id=engine),
        tasks={},
        state_events=NS(
            states=[], events=[NS(id=e) for e in events], inputs=[]),
    )


class TestParameterizedAc(unittest.TestCase):
    def test_no_sys_html_ac_does_not_fabricate_systems(self):
        params = integ_params(_session(), _bundle(nar_ids=["NAR-001"]))
        self.assertEqual(params["system_req_ids"], [])
        ac = acceptance_criteria_for(params)
        self.assertEqual([a["ac_id"] for a in ac],
                         [f"INTEG-RUNTIME-AC{i}" for i in range(1, 7)])
        text = " ".join(a["text"] for a in ac)
        self.assertIn("无 SYS", text)
        self.assertIn("NAR-001", text)
        rules = produce_rules_for(params)
        review = review_note_for(params)
        for needle in XIYOU_NEEDLES + ("SYS-001", "SYS-002"):
            self.assertNotIn(needle, text + rules + review, needle)
        self.assertIn("不得编造", rules)

    def test_generic_sys_ids_drive_ac_and_rules(self):
        params = integ_params(
            _session(events=["EVT_START"]),
            _bundle(sys_ids=["SYS-101", "SYS-102"], nar_ids=["NAR-007"]))
        text = " ".join(a["text"] for a in acceptance_criteria_for(params))
        rules = produce_rules_for(params)
        for needle in ("SYS-101", "SYS-102",
                       "game/src/systems/sys-101/sys-101_system.json",
                       "game/src/systems/sys-102/sys-102_system.json"):
            self.assertIn(needle, text, needle)
            self.assertIn(needle, rules, needle)
        self.assertIn("EVT_START", rules)
        for needle in XIYOU_NEEDLES:
            self.assertNotIn(needle, text + rules, needle)

    def test_enrich_context_godot_no_sys(self):
        ctx = {"output_contract": {}, "guidance_notes": []}
        enrich_context(ctx, _session(engine="godot4-2d"),
                       _bundle(nar_ids=["NAR-001"]))
        self.assertEqual(ctx["requirement"]["write_scope"], GODOT_WRITE_SCOPE)
        self.assertEqual(ctx["requirement"]["system_req_ids"], [])
        self.assertEqual(ctx["output_contract"]["required_files"],
                         GODOT_REQUIRED_FILES)
        joined = str(ctx)
        for needle in XIYOU_NEEDLES:
            self.assertNotIn(needle, joined, needle)
        self.assertIn("project.godot", joined)


class TestGodotScopeAndStaticGate(unittest.TestCase):
    GODOT_FILES = [
        {"path": "game/project.godot",
         "text": 'config_version=5\nrun/main_scene="res://scenes/main.tscn"\n'},
        {"path": "game/scenes/main.tscn",
         "text": '[gd_scene load_steps=2 format=3]\n'
                 '[ext_resource type="Script" path="res://src/main.gd" id="1"]\n'},
        {"path": "game/src/main.gd", "text": "extends Node2D\nfunc _ready():\n\tpass\n"},
        {"path": "game/scripts/runtime_core.gd", "text": "extends RefCounted\n"},
        {"path": "game/tests/integration/runtime_integration.gd",
         "text": "extends SceneTree\nfunc _init():\n\tquit(0)\n"},
    ]

    def test_scope_by_engine_and_release_plan_parity(self):
        self.assertEqual(write_scope_for("godot4-2d"), GODOT_WRITE_SCOPE)
        self.assertEqual(write_scope_for("html5-web"), WRITE_SCOPE)
        self.assertEqual(write_scope_for(None), WRITE_SCOPE)
        self.assertEqual(list(GODOT_RUNTIME_SCOPE), GODOT_WRITE_SCOPE)
        self.assertEqual(runtime_scope_for("godot4-2d"), GODOT_RUNTIME_SCOPE)
        self.assertEqual(build_task(["SYS-101"], engine="godot4-2d").writable_paths,
                         GODOT_WRITE_SCOPE)
        self.assertEqual(build_task(["SYS-101"]).writable_paths, WRITE_SCOPE)
        entry = group_entry(business_milestones=["M1"], engine="godot4-2d")
        self.assertEqual(
            entry["item_policies"]["INTEG-RUNTIME"]["write_scope"],
            GODOT_WRITE_SCOPE)
        self.assertEqual(runtime_task(["A"], engine="godot4-2d").writable_paths,
                         GODOT_WRITE_SCOPE)
        self.assertIn("game/project.godot", scope_override_for("godot4-2d"))
        self.assertIn("game/src/main.js", scope_override_for("html5-web"))

    def test_godot_static_gate_passes_without_sys(self):
        self.assertEqual(
            static_violations(self.GODOT_FILES, system_declarations=[],
                              engine="godot4-2d"), [])

    def test_godot_static_gate_loads_real_declaration(self):
        files = [dict(f) for f in self.GODOT_FILES]
        files[-1] = {
            "path": "game/tests/integration/runtime_integration.gd",
            "text": ("extends SceneTree\n"
                     "func _init():\n"
                     "\tvar raw = FileAccess.get_file_as_string("
                     '"res://src/systems/sys-101/sys-101_system.json")\n'
                     "\tvar decl = JSON.parse_string(raw)\n\tquit(0 if decl else 1)\n"),
        }
        decl = ["game/src/systems/sys-101/sys-101_system.json"]
        self.assertEqual(
            static_violations(files, system_declarations=decl,
                              engine="godot4-2d"), [])
        # 未加载真实声明 -> 整包拒绝
        violations = static_violations(
            self.GODOT_FILES, system_declarations=decl, engine="godot4-2d")
        self.assertTrue(any("未加载真实系统声明" in v for v in violations),
                        violations)

    def test_godot_static_gate_rejects_html_and_embedded(self):
        html_files = [
            {"path": "game/src/main.js", "text": "export {};\n"},
            {"path": "game/index.html",
             "text": '<script src="./src/main.js"></script>'},
        ]
        violations = static_violations(
            html_files, system_declarations=[], engine="godot4-2d")
        self.assertTrue(any("超出写域" in v for v in violations), violations)
        self.assertTrue(any("缺少必备文件" in v for v in violations), violations)
        embedded = [dict(f) for f in self.GODOT_FILES]
        embedded[-1] = {
            "path": "game/tests/integration/runtime_integration.gd",
            "text": 'extends SceneTree\nvar decl = {"transitions": []}\n',
        }
        violations = static_violations(
            embedded, system_declarations=[], engine="godot4-2d")
        self.assertTrue(any("内嵌自造" in v for v in violations), violations)

    def test_collect_reference_godot(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("game/project.godot", "game/scenes/main.tscn",
                        "game/src/main.gd", "game/src/main.js",
                        "game/tests/integration/runtime_integration.gd"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x\n", encoding="utf-8")
            ref = collect_reference(root, "head", engine="godot4-2d")
            paths = [f["path"] for f in ref["files"]]
            self.assertIn("game/project.godot", paths)
            self.assertIn("game/scenes/main.tscn", paths)
            self.assertNotIn("game/src/main.js", paths)

    def test_system_declarations_empty_bundle_means_no_sys(self):
        session = _session()
        session.tasks = {
            "SYS-101": NS(kind=TaskKind.SYS, req_id="SYS-101")}
        self.assertEqual(system_declarations_for(session, _bundle()), [])
        self.assertEqual(
            system_declarations_for(session, _bundle(sys_ids=["SYS-101"])),
            ["game/src/systems/sys-101/sys-101_system.json"])


class TestQaFinalNoSys(unittest.TestCase):
    def _rec(self, result, mode, check_id="QA_FINAL.SCENARIO.REPLAY"):
        return NS(check_id=check_id, result=result, run_mode=mode)

    def test_not_applicable_is_not_blocking(self):
        blocking, notes = scenario_replay_outcomes(
            [self._rec("NOT_APPLICABLE", "NONE")])
        self.assertEqual(blocking, [])
        self.assertEqual(len(notes), 1)

    def test_sys_replay_still_hard_checked(self):
        for result, mode in (("NOT_RUN", "NONE"), ("FAIL", "REAL"),
                             ("PASS", "MOCK")):
            blocking, _ = scenario_replay_outcomes([self._rec(result, mode)])
            self.assertEqual(len(blocking), 1, (result, mode))
        blocking, notes = scenario_replay_outcomes([self._rec("PASS", "REAL")])
        self.assertEqual((blocking, notes), ([], []))


class TestScenarioApprovedByPlan(unittest.TestCase):
    def _published(self):
        session = NS(project_id="p", spec_version="v1", canonical_sha256="h" * 64,
                     tech_profile=NS(engine_plugin_id="html5-web"), tasks={})
        plan = {"revision_seq": 1,
                "groups": {"BOOT": {"group_id": "BOOT", "required": True,
                                    "task_ids": ["TECH-001"], "depends_on": []}},
                "task_edges": {"TECH-001": []}}
        return publish_plan(session, plan)

    def test_binding_rules(self):
        published = self._published()
        binding = scenario_approval_binding(
            published, contract_plan_sha256=published["plan_sha256"],
            scenario_files={})
        self.assertEqual(binding["mode"], "approved-by-plan")
        self.assertEqual(binding["handoff_sha256"], "h" * 64)
        # 逐文件预批准 -> 旧严格口径
        self.assertIsNone(scenario_approval_binding(
            published, contract_plan_sha256=published["plan_sha256"],
            scenario_files={"game/tests/scenarios/sys-101/a.json": "a" * 64}))
        # 计划摘要不符 / 无计划 -> 不解锁
        self.assertIsNone(scenario_approval_binding(
            published, contract_plan_sha256="b" * 64, scenario_files={}))
        self.assertIsNone(scenario_approval_binding(None, scenario_files={}))

    def test_receipt_and_gate_with_authored_scenarios(self):
        published = self._published()
        manifest = {"authorization_id": "boot-approval",
                    "graph_sha256": published["plan_sha256"]}
        plan = {
            "graph_sha256": published["plan_sha256"],
            "groups": {"BOOT": {}},
            "dispatched": {"BOOT": {"manifest": manifest}},
            "published_plan": published,
        }
        contract = {
            "project_id": "p", "spec_version": "v1",
            "approval_id": "fixture-approval",
            "plan_sha256": published["plan_sha256"],
            "scenario_files": {}, "scenario_sha256": stable_json_sha256({}),
            "required_groups": ["BOOT"], "optional_groups": [],
            "engine": "html5-web",
            "html_cases": [{"id": "finish", "steps": [
                {"id": "click", "click": "#go", "selector": "#state",
                 "before": "playing", "after": "won", "outcome": "win"}]}],
        }
        with TemporaryDirectory() as tmp:
            merger = TotalMerger(tmp, release_contracts=[contract],
                                 release_plan_provider=lambda *_: plan)
            merger._ensure_integration("p", "v1")
            git = merger._git("p", "v1")
            repo = git.repo_dir
            base = main_head(git)
            main_js = repo / "game/src/main.js"
            main_js.parent.mkdir(parents=True, exist_ok=True)
            main_js.write_text("export const x = 1;\n", encoding="utf-8")
            scenario = repo / "game/tests/scenarios/sys-101/case.json"
            scenario.parent.mkdir(parents=True, exist_ok=True)
            scenario.write_text('{"scenario_id": "S1"}\n', encoding="utf-8")
            run_git(git, ["add", "--", "game"])
            run_git(git, ["commit", "-m", "BOOT"])
            commit = main_head(git)
            files = [{"path": "game/src/main.js",
                      "sha256": compute_file_sha256(main_js)}]
            artifacts = {"TECH-001": {"version": 1, "files": files}}
            auth = {**manifest, "manifest_sha256": stable_json_sha256(manifest)}
            entry = {"release_authorization": auth}
            row = {"project_id": "p", "spec_version": "v1", "group_id": "BOOT",
                   "package_sha256": stable_json_sha256(artifacts),
                   "candidate_id": "boot-candidate", "candidate_commit": commit,
                   "integration_base": base,
                   "candidate_tree": head_tree(git, commit), "status": "MERGED",
                   "payload": {"group_entry": entry, "artifacts": artifacts}}
            outcome = NS(
                candidate_commit=commit, integration_base=base,
                candidate_tree=row["candidate_tree"],
                managed_outputs=["game/tests/scenarios/sys-101/case.json"],
                tree_files={
                    "game/src/main.js": files[0]["sha256"],
                    "game/tests/scenarios/sys-101/case.json":
                        compute_file_sha256(scenario)},
                verification=[{"result": "PASS"}])
            release_contract = merger._release_contract("p", "v1")
            effective, binding, actual = merger._effective_scenario_contract(
                "p", "v1", git, commit, release_contract)
            self.assertIsNotNone(binding)
            self.assertEqual(
                list(actual), ["game/tests/scenarios/sys-101/case.json"])
            proof = build_candidate_receipt(
                git, row, outcome, entry, artifacts, [], {},
                contract=effective)
            proof = merger._bind_receipt_scenario(
                proof, release_contract, binding, actual)
            self.assertEqual(proof["release_binding"], release_contract.identity)
            self.assertEqual(proof["scenario_approval"]["scenario_files"], actual)
            row["receipt"] = {"release_receipt": proof, "verification_mode": "real"}
            merger.store.insert_package(row)
            _, gate = merger._release_gate("p", "v1", git, commit,
                                           engine="html5-web")
            self.assertEqual(
                gate["scenario_approval"]["scenario_files"], actual)
            # 合流后改场景 -> 发布门拦截
            scenario.write_text('{"scenario_id": "tampered"}\n', encoding="utf-8")
            run_git(git, ["add", "--", "game"])
            run_git(git, ["commit", "-m", "tamper"])
            with self.assertRaises(IntegrationError):
                merger._release_gate("p", "v1", git, main_head(git),
                                     engine="html5-web")


class TestMachineFailureRetry(unittest.TestCase):
    def _merger(self, retries=1):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return TotalMerger(tmp.name, machine_failure_retries=retries)

    def test_machine_failure_retried_once_then_succeeds(self):
        merger = self._merger()
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise IntegrationError("E8_L2_QA_MODEL_FAILED", "model down")
            return "merged"

        self.assertEqual(merger._run_with_machine_retry(flaky), "merged")
        self.assertEqual(len(calls), 2)

    def test_non_machine_and_exhausted_not_retried(self):
        merger = self._merger()
        calls = []

        def bad():
            calls.append(1)
            raise IntegrationError("E8_L1_FAILED", "real failure")

        with self.assertRaises(IntegrationError):
            merger._run_with_machine_retry(bad)
        self.assertEqual(len(calls), 1)

        merger0 = self._merger(retries=0)
        calls.clear()

        def machine():
            calls.append(1)
            raise IntegrationError("E8_L2_QA_MODEL_FAILED", "model down")

        with self.assertRaises(IntegrationError):
            merger0._run_with_machine_retry(machine)
        self.assertEqual(len(calls), 1)


class TestPublishedPlanGodotCompat(unittest.TestCase):
    def test_godot_plan_validates(self):
        tasks = {
            "TECH-001": TaskRecord(
                task_id="TECH-001", title="tech", kind=TaskKind.TECH,
                dev_stage="DEV_STAGE_1", role="ROLE_TECH_LEAD"),
            "INTEG-RUNTIME": runtime_task(["TECH-001"], engine="godot4-2d"),
        }
        session = NS(project_id="p", spec_version="v1",
                     canonical_sha256="h" * 64,
                     tech_profile=NS(engine_plugin_id="godot4-2d"),
                     tasks=tasks)
        plan = {"revision_seq": 1, "groups": {
            "TG-BOOTSTRAP-TECH": {"group_id": "TG-BOOTSTRAP-TECH",
                                  "required": True, "task_ids": ["TECH-001"],
                                  "depends_on": []},
            "TG-INTEG-RUNTIME": {"group_id": "TG-INTEG-RUNTIME",
                                 "required": True,
                                 "task_ids": ["INTEG-RUNTIME"],
                                 "depends_on": ["TG-BOOTSTRAP-TECH"]},
        }, "task_edges": {"TECH-001": [], "INTEG-RUNTIME": ["TECH-001"]}}
        published = publish_plan(session, plan)
        self.assertEqual(validate_published_plan(session, published), published)
        self.assertEqual(tasks["INTEG-RUNTIME"].writable_paths,
                         list(GODOT_RUNTIME_SCOPE))


if __name__ == "__main__":
    unittest.main()

"""正式运行时联调包（TG-INTEG-RUNTIME / INTEG-RUNTIME）机制测试。

覆盖：精确写域与禁写、生产提示/AC 要点、模板与 auto 计划形状、纯增组
plan 扩展（既有 state 不冻结）、mock 全链六组合入 + expected 六组收尾
（mock 不 accept）、联调静态门、上下文注入。
"""

from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
V2_TPL = ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
M01_CORE = "TG-GDD-M01-CORE"
M01_MEDIA = "TG-GDD-M01-MEDIA"
M02_CORE = "TG-GDD-M02-CORE"
M02_MEDIA = "TG-GDD-M02-MEDIA"
INTEG = "TG-INTEG-RUNTIME"
ALL_GROUPS = [BOOT, M01_CORE, M01_MEDIA, M02_CORE, M02_MEDIA, INTEG]


def _runtime(state_root: Path, template: Path = V2_TPL):
    from execution_plane.server import StandaloneExecutionRuntime

    rt = StandaloneExecutionRuntime(
        {"state_root": str(state_root),
         "execution_templates": [str(template)],
         "integration_owner": "execution"},
        base_dir=ROOT, force_mock=True,
    )
    rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
    return rt


class TestWriteScopeAndPrompt(unittest.TestCase):
    def test_exact_write_scope_and_forbidden(self):
        from execution_plane.integ_runtime import FORBIDDEN_PATHS, WRITE_SCOPE
        from se_contracts.write_scope import is_path_allowed

        self.assertEqual(WRITE_SCOPE, [
            "game/src/main.js",
            "game/index.html",
            "game/styles.css",
            "game/src/modules/",
            "game/tests/integration/",
        ])
        # 文件项只授权该文件本身，目录项授权其下任意文件。
        self.assertTrue(is_path_allowed("game/src/main.js", WRITE_SCOPE))
        self.assertFalse(is_path_allowed("game/src/main.js/evil.js", WRITE_SCOPE))
        self.assertFalse(is_path_allowed("game/src/other.js", WRITE_SCOPE))
        self.assertTrue(is_path_allowed(
            "game/src/modules/gdd-m01/runtime_core.js", WRITE_SCOPE))
        self.assertTrue(is_path_allowed(
            "game/src/modules/gdd-ship/runtime_core.js", WRITE_SCOPE))
        self.assertTrue(is_path_allowed(
            "game/tests/integration/runtime.test.mjs", WRITE_SCOPE))
        self.assertTrue(is_path_allowed("game/styles.css", WRITE_SCOPE))
        self.assertFalse(is_path_allowed("game/styles/theme_tokens.css", WRITE_SCOPE))
        for forbidden in (
            "game/src/systems/sys-001/sys-001_system.json",
            "game/src/systems/sys-002/sys-002_system.json",
            "game/src/generated/narrative_index.json",
            "game/src/modules/gdd-m01/module_binding.json",
            "game/src/modules/gdd-m02/module_binding.json",
            "contracts/state_events.json",
            "game/contracts/tech_profile.yaml",
            "game/package.json",
        ):
            # module_binding 在 game/src/modules/ 写域目录下，靠提示禁写 + 静态门外
            # 的合流再生覆盖；其余必须被写域直接拒绝。
            if forbidden.endswith("/module_binding.json"):
                self.assertIn("game/src/modules/", WRITE_SCOPE)
                continue
            self.assertFalse(is_path_allowed(forbidden, WRITE_SCOPE), forbidden)
        for prefix in FORBIDDEN_PATHS:
            self.assertNotIn(prefix, WRITE_SCOPE)

    def test_template_scope_matches_definition(self):
        from execution_plane.config import load_templates
        from execution_plane.integ_runtime import WRITE_SCOPE

        tpl = load_templates([str(V2_TPL)], ROOT)[(PROJECT, SPEC)]
        group = next(g for g in tpl.groups if g.group_id == INTEG)
        self.assertEqual(group.group_kind, "integration")
        self.assertEqual(sorted(group.depends_on),
                         sorted([M01_CORE, M01_MEDIA, M02_CORE, M02_MEDIA]))
        self.assertEqual(len(group.items), 1)
        self.assertEqual(group.items[0].task_id, "INTEG-RUNTIME")
        self.assertEqual(group.items[0].write_scope, WRITE_SCOPE)

    def test_produce_rules_and_ac_cover_contract_points(self):
        from execution_plane.integ_runtime import (
            FORBIDDEN_PATHS,
            REQUIRED_FILES,
            REQUIRED_TEST_FILES,
            WRITE_SCOPE,
            acceptance_criteria_for,
            produce_rules_for,
            review_note_for,
            scope_override_for,
        )

        params = {
            "engine": "html5-web",
            "engine_family": "html",
            "engine_plugin_id": "html5-web",
            "system_req_ids": ["SYS-001", "SYS-002"],
            "narrative_req_ids": ["NAR-001", "NAR-002"],
            "art_req_ids": [],
            "audio_req_ids": [],
            "event_ids": ["EVT_DRINK_RIVER_WATER"],
            "input_ids": ["IN_CONCEAL_DISGUISE", "IN_SPRING_SAMPLE_SAMPLE"],
            "write_scope": list(WRITE_SCOPE),
            "required_files": list(REQUIRED_FILES),
            "required_test_files": list(REQUIRED_TEST_FILES),
            "forbidden_paths": list(FORBIDDEN_PATHS),
        }
        rules = produce_rules_for(params)
        for needle in (
            "纯运行时核心", "systems 数组", "SYS-001", "SYS-002",
            "binds/when", "when.state_condition", "when.event_trigger",
            "binds.event_trigger", "EVT_DRINK_RIVER_WATER",
            "{input: id, seq}",
            "单调", "剥掉", "game/ 前缀", "SKELETON", "placeholder",
            "typeof", "DOM 桩", "game/tests/integration/",
            "runtime_integration.test.mjs", "main_dom_smoke.test.mjs",
            "整包替换", "漏交即删除",
            "严禁硬编码", "module_binding", "generated",
            # 改版最小修改（整包重写回归修复）：上一版原文基础上改、
            # 未提及文件逐字保留；禁 jsdom / import.meta patch。
            "最小修改", "逐字保留", "jsdom", "import.meta",
            # 假声明静态门同步：测试只能加载真实 *_system.json、禁内嵌
            # transitions/on_input/on_event；SYS-001 隐瞒涨阶/真品试样
            # 破咒、SYS-002 疑心算术按真实声明断言；旧内嵌声明不属
            # 逐字保留范围。
            "sys-001_system.json", "sys-002_system.json", "禁止内嵌",
            "transitions/on_input/on_event", "readFileSync", "JSON.parse",
            "按真实声明逐条断言 transitions",
        ):
            self.assertIn(needle, rules, needle)
        # 通用解析：不得硬编码具体叙事/美术/音频条目 id。
        self.assertIsNone(re.search(r"\b(?:NAR|ART|AUD)-\d{3}\b", rules))
        review = review_note_for(params)
        self.assertIn("binds/when", review)
        self.assertIn("game/src/main.js", scope_override_for("html5-web"))
        ac_text = " ".join(a["text"] for a in acceptance_criteria_for(params))
        for needle in ("BUILD.SMOKE", "集成测试闭环", "DOM 桩",
                       "SKELETON", "binds/when", "{input: id, seq}",
                       "runtime_integration.test.mjs",
                       "main_dom_smoke.test.mjs",
                       "sys-001_system.json", "sys-002_system.json",
                       "禁止内嵌", "transitions/on_input/on_event",
                       "按真实声明逐条断言",
                       "增量返工模式下未改动写域文件由平台自动保留合并"):
            self.assertIn(needle, ac_text, needle)
        self.assertIn("runtime_integration.test.mjs", review)
        self.assertIn("main_dom_smoke.test.mjs", review)
        self.assertIn("sys-001_system.json", review)
        self.assertIn("内嵌 transitions/on_input/on_event", review)
        self.assertEqual(
            [a["ac_id"] for a in acceptance_criteria_for(params)],
            [f"INTEG-RUNTIME-AC{i}" for i in range(1, 7)])

    def test_static_violations_gate(self):
        from execution_plane.integ_runtime import (
            REQUIRED_FILES, REQUIRED_TEST_FILES, static_violations,
        )
        declarations = [
            "game/src/systems/sys-001/sys-001_system.json",
            "game/src/systems/sys-002/sys-002_system.json",
        ]

        self.assertEqual(REQUIRED_TEST_FILES, [
            "game/tests/integration/runtime_integration.test.mjs",
            "game/tests/integration/main_dom_smoke.test.mjs",
        ])
        self.assertTrue(set(REQUIRED_TEST_FILES) <= set(REQUIRED_FILES))
        # 合法形态：runtime_integration fs 读真实 sys-001/sys-002 声明
        # 原文件注入；只读引用真实声明字段（find/===）不算内嵌。
        load_real = (
            "import { readFileSync } from 'node:fs';\n"
            "const sys001 = JSON.parse(readFileSync(new URL("
            "'../../src/systems/sys-001/sys-001_system.json', "
            "import.meta.url), 'utf8'));\n"
            "const sys002 = JSON.parse(readFileSync(new URL("
            "'../../src/systems/sys-002/sys-002_system.json', "
            "import.meta.url), 'utf8'));\n"
            "const t = sys001.transitions.find("
            "x => x.on_input === 'IN_SPRING_SAMPLE_SAMPLE');\n"
            "if (!t || t.on_event !== undefined) throw new Error('decl');\n"
            "console.log(sys001, sys002);\n")
        ok = [
            {"path": "game/src/main.js",
             "text": (
                 "import { createRuntime } from './platform/rule_runtime.mjs';\n"
                 "export { createRuntime };\n"
                 "const btn = typeof document !== 'undefined' && document.querySelector"
                 " ? document.querySelector('[data-testid=\"game-start\"]') : null;\n"
                 "const stateNode = typeof document !== 'undefined' && document.querySelector"
                 " ? document.querySelector('[data-testid=\"game-state\"]') : null;\n"
                 "let progress = 0;\n"
                 "export const systems = [];\n"
                 "if (btn && stateNode) {\n"
                 "  btn.addEventListener('click', () => {\n"
                 "    progress += 1;\n"
                 "    stateNode.dataset.gameState = progress >= 1 ? 'won' : 'playing';\n"
                 "  });\n"
                 "}\n"
             )},
            {"path": "game/index.html",
             "text": (
                 '<!doctype html><html><body>'
                 '<button data-testid="game-start" type="button">开始</button>'
                 '<output data-testid="game-state" data-game-state="playing"></output>'
                 '<script type="module" src="./src/main.js"></script>'
                 '</body></html>'
             )},
            {"path": "game/tests/integration/runtime_integration.test.mjs",
             "text": load_real},
            {"path": "game/tests/integration/main_dom_smoke.test.mjs",
             "text": "console.log('ok');\n"},
        ]
        self.assertEqual(static_violations(ok, system_declarations=declarations), [])
        # import 形态加载真实声明同样合法。
        import_real = [
            ok[0], ok[1],
            {"path": "game/tests/integration/runtime_integration.test.mjs",
             "text": ("import sys001 from "
                      "'../../src/systems/sys-001/sys-001_system.json' "
                      "with { type: 'json' };\n"
                      "import sys002 from "
                      "'../../src/systems/sys-002/sys-002_system.json' "
                      "with { type: 'json' };\n"
                      "console.log(sys001, sys002);\n")},
            ok[3],
        ]
        self.assertEqual(static_violations(import_real, system_declarations=declarations), [])
        # 内嵌假声明回归（2026-12-17：T04/T05 把试样写成涨阶，与真实
        # SYS-001 T07 破咒矛盾）：整包拒绝，点名文件 + 内嵌定义，且两个
        # 真实声明未加载也被点名。
        fake_decl = [
            ok[0], ok[1],
            {"path": "game/tests/integration/runtime_integration.test.mjs",
             "text": ("const SYS001 = { transitions: [\n"
                      "  { id: 'T04', on_input: 'IN_SPRING_SAMPLE_SAMPLE',"
                      " effects: [{ op: 'add', value: 1 }] },\n"
                      "  { id: 'T05', on_input: 'IN_CONCEAL_DISGUISE' },\n"
                      "] };\n"
                      "const SYS002 = { transitions: ["
                      "{ id: 'X1', on_event: 'EVT_X' }] };\n"
                      "console.log(SYS001, SYS002);\n")},
            ok[3],
        ]
        violations = static_violations(fake_decl, system_declarations=declarations)
        self.assertTrue(any(
            "runtime_integration.test.mjs" in v and "内嵌自造系统声明" in v
            and "transitions" in v and "on_input/on_event" in v
            for v in violations), violations)
        for rel in ("game/src/systems/sys-001/sys-001_system.json",
                    "game/src/systems/sys-002/sys-002_system.json"):
            self.assertTrue(any(
                "未加载真实系统声明" in v and rel in v
                for v in violations), (rel, violations))
        # 只加载 sys-001、漏 sys-002：只点名漏的那个。
        only_sys001 = [
            ok[0], ok[1],
            {"path": "game/tests/integration/runtime_integration.test.mjs",
             "text": load_real.split("const sys002")[0]
             + "console.log(sys001);\n"},
            ok[3],
        ]
        violations = static_violations(only_sys001, system_declarations=declarations)
        self.assertTrue(any("sys-002_system.json" in v
                            and "未加载真实系统声明" in v
                            for v in violations), violations)
        self.assertFalse(any("sys-001_system.json" in v
                             and "未加载真实系统声明" in v
                             for v in violations), violations)
        # main_dom_smoke 内嵌假声明（fetch 桩自造响应）同样整包拒绝点名；
        # runtime 已加载真实声明时不误报未加载。
        smoke_fake = [
            ok[0], ok[1], ok[2],
            {"path": "game/tests/integration/main_dom_smoke.test.mjs",
             "text": ("globalThis.fetch = async () => ({ json: async () => "
                      "({ transitions: [{ id: 'T04', "
                      "on_input: 'IN_SPRING_SAMPLE_SAMPLE' }] }) });\n")},
        ]
        violations = static_violations(smoke_fake, system_declarations=declarations)
        self.assertTrue(any(
            "main_dom_smoke.test.mjs" in v and "内嵌自造系统声明" in v
            for v in violations), violations)
        self.assertFalse(any("未加载真实系统声明" in v
                             for v in violations), violations)
        # 改版漏交测试回归（2026-12-17 bea0e1c）：运行时文件齐全、测试
        # 目录全缺 -> 两个必备测试文件都被点名，整包拒绝（生产侧与总
        # 合流侧共用本函数）。
        revise_no_tests = ok[:2] + [
            {"path": "game/src/modules/gdd-m01/runtime_core.js",
             "text": "export {};\n"}]
        violations = static_violations(revise_no_tests, system_declarations=declarations)
        for rel in REQUIRED_TEST_FILES:
            self.assertTrue(
                any(rel in v and "必备集成测试" in v for v in violations),
                (rel, violations))
        # 只交一个测试文件同样拒绝，且只点名缺的那个。
        one_test = ok[:3]
        violations = static_violations(one_test, system_declarations=declarations)
        self.assertTrue(any("main_dom_smoke.test.mjs" in v
                            for v in violations))
        self.assertFalse(any("runtime_integration.test.mjs" in v
                             for v in violations))
        bad = [
            {"path": "game/src/main.js", "text": "// SKELETON placeholder\n"},
            {"path": "game/src/generated/narrative_index.json", "text": "{}"},
        ]
        violations = static_violations(bad, system_declarations=declarations)
        self.assertTrue(any("SKELETON" in v for v in violations))
        self.assertTrue(any("placeholder" in v for v in violations))
        self.assertTrue(any("超出写域" in v for v in violations))
        self.assertTrue(any("index.html" in v for v in violations))


class TestPlanShape(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="se-integ-plan-")
        self.addCleanup(temp.cleanup)
        self.rt = _runtime(Path(temp.name) / "state")
        self.session = self.rt._sessions[PROJECT]
        self.bundle = self.rt._bundles[PROJECT]

    def test_session_task_definition(self):
        from se_contracts.schemas import TaskKind

        task = self.session.tasks["INTEG-RUNTIME"]
        self.assertEqual(task.kind, TaskKind.SYS)  # system 工种
        self.assertIsNone(task.req_id)
        self.assertIsNone(task.gdd_ref)
        self.assertEqual(task.depends_on, [
            "ART-001", "ART-002", "AUD-001", "AUD-002",
            "NAR-001", "NAR-002", "SYS-001", "SYS-002"])
        # 控制面节点保持原样。
        self.assertIn("INTEG-GDD-M01", self.session.tasks)
        self.assertIn("INTEG-GDD-M02", self.session.tasks)

    def test_template_plan_six_groups(self):
        from execution_plane.config import load_templates
        from execution_plane.integ_runtime import WRITE_SCOPE, expected_groups
        from execution_plane.plan import build_execution_plan

        tpl = load_templates([str(V2_TPL)], ROOT)[(PROJECT, SPEC)]
        plan = build_execution_plan(self.session, self.bundle, template=tpl)
        self.assertEqual(list(plan["groups"]), ALL_GROUPS)
        entry = plan["groups"][INTEG]
        self.assertEqual(entry["group_kind"], "integration")
        self.assertIsNone(entry["gdd_ref"])
        self.assertEqual(entry["disciplines_present"], ["system"])
        self.assertEqual(sorted(entry["depends_on"]),
                         sorted([M01_CORE, M01_MEDIA, M02_CORE, M02_MEDIA]))
        self.assertEqual(entry["external_tasks"], [])
        self.assertEqual(
            entry["item_policies"]["INTEG-RUNTIME"]["write_scope"], WRITE_SCOPE)
        self.assertEqual(expected_groups(plan["groups"]), ALL_GROUPS)

    def test_auto_plan_includes_integration_group(self):
        from execution_plane.plan import build_execution_plan

        plan = build_execution_plan(self.session, self.bundle)
        self.assertIn(INTEG, plan["groups"])
        self.assertEqual(sorted(plan["groups"][INTEG]["depends_on"]),
                         ["TG-GDD-M01", "TG-GDD-M02"])

    def test_context_enrichment(self):
        from execution_plane.integ_runtime import enrich_context
        from se_contracts.context import pack_task_context

        task = self.session.tasks["INTEG-RUNTIME"]
        ctx = enrich_context(
            pack_task_context(self.session, self.bundle, task),
            self.session, self.bundle)
        self.assertEqual(len(ctx["acceptance_criteria"]), 6)
        self.assertEqual(ctx["requirement"]["system_req_ids"],
                         ["SYS-001", "SYS-002"])
        self.assertEqual(ctx["output_contract"]["required_files"], [
            "game/src/main.js", "game/index.html",
            "game/tests/integration/runtime_integration.test.mjs",
            "game/tests/integration/main_dom_smoke.test.mjs",
        ])
        input_ids = {i["id"] for i in ctx["state_event_contract"]["inputs"]}
        self.assertTrue(input_ids)

    def test_plan_extension_predicate(self):
        from execution_plane.config import load_templates
        from execution_plane.integ_runtime import plan_extension_added_groups
        from execution_plane.plan import build_execution_plan

        tpl = load_templates([str(V2_TPL)], ROOT)[(PROJECT, SPEC)]
        draft = build_execution_plan(self.session, self.bundle, template=tpl)
        # 模拟 state5 旧 plan：五组、无联调任务边、已派发三组。
        old = copy.deepcopy(draft)
        del old["groups"][INTEG]
        del old["task_edges"]["INTEG-RUNTIME"]
        old["graph_sha256"] = "0" * 64
        old["dispatched"] = {BOOT: {}, M01_CORE: {}, M01_MEDIA: {}}
        self.assertEqual(plan_extension_added_groups(old, draft), [INTEG])
        # 篡改既有组条目 -> 不是扩展。
        tampered = copy.deepcopy(old)
        tampered["groups"][M01_CORE]["depends_on"] = []
        self.assertIsNone(plan_extension_added_groups(tampered, draft))
        # 改既有任务边 -> 不是扩展。
        tampered2 = copy.deepcopy(old)
        tampered2["task_edges"]["SYS-001"] = []
        self.assertIsNone(plan_extension_added_groups(tampered2, draft))


class ChainFixture(unittest.TestCase):
    """mock 全链驱动（与 test_total_merger 同搭法）。"""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="se-integ-chain-")
        self.addCleanup(temp.cleanup)
        self.state_root = Path(temp.name) / "state"
        self.rt = _runtime(self.state_root)

    def snapshot(self):
        return self.rt.get_snapshot(PROJECT)

    def group(self, gid):
        return self.snapshot()["groups"].get(gid)

    def integration(self):
        return self.snapshot()["integration"] or {}

    def cmd(self, action, gid=None, **values):
        body = {"command_id": str(uuid4()), "spec_version": SPEC}
        if gid:
            body["group_id"] = gid
            grp = self.group(gid)
            if grp:
                body["authorization_id"] = grp["manifest"]["authorization_id"]
                body.setdefault("expected_revision", grp["state_revision"])
                if grp.get("candidate"):
                    body.setdefault("candidate_id", grp["candidate"]["candidate_id"])
                    body.setdefault(
                        "package_sha256", grp["candidate"]["package_sha256"])
        body.update(values)
        return self.rt.apply_command(PROJECT, action, body)

    def produce_all(self, gid):
        for _ in range(40):
            items = self.group(gid)["items"]
            if all(i["state"] == "APPROVED" for i in items.values()):
                return
            progressed = False
            for tid, item in items.items():
                if item["state"] == "PENDING_GOD":
                    art = item["artifact"]
                    self.cmd("approve", gid, task_id=tid,
                             expected_revision=item["state_revision"],
                             artifact_version=art["version"], sha256=art["sha256"])
                    progressed = True
                elif item.get("can_claim"):
                    self.cmd("claim", gid, task_id=tid,
                             expected_revision=item["state_revision"])
                    item = self.group(gid)["items"][tid]
                    self.cmd("submit", gid, task_id=tid,
                             expected_revision=item["state_revision"],
                             generation=item["claim"]["generation"],
                             claim_token=item["claim"]["token"])
                    progressed = True
                if progressed:
                    break
            self.assertTrue(progressed, f"{gid} 生产停滞")
        self.fail(f"{gid} 生产未在 40 步内完成")

    def merge_group(self, gid):
        self.cmd("dispatch", gid)
        self.produce_all(gid)
        self.cmd("candidate", gid)
        self.cmd("deliver", gid)
        self.cmd("receive", gid)
        delivery = self.group(gid)["delivery"]
        if delivery["status"] == "TECH_ACCEPTED":
            self.cmd("activate", gid, approved_by="human_director",
                     audit_id=f"audit-{uuid4().hex[:8]}")
            delivery = self.group(gid)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE",
                         f"{gid} 未合入: {delivery}")
        return delivery


class TestIntegrationChain(ChainFixture):
    def test_dispatch_blocked_until_production_merged(self):
        self.merge_group(BOOT)
        with self.assertRaises(Exception) as ctx:
            self.cmd("dispatch", INTEG)
        self.assertIn("前置", str(getattr(ctx.exception, "message", ctx.exception)))

    def test_six_groups_merge_and_expected_manifest(self):
        for gid in ALL_GROUPS[:-1]:
            self.merge_group(gid)
        self.assertEqual(self.integration()["counts"]["merged"], 5)
        head_before = self.integration()["head_commit_short"]
        self.merge_group(INTEG)
        integ = self.integration()
        self.assertEqual(integ["counts"]["merged"], 6)
        self.assertNotEqual(integ["head_commit_short"], head_before)
        # 联调产物真落总工程：入口含 systems 注册、无骨架残留。
        manifests = sorted(self.state_root.rglob(".se-total.json"),
                           key=lambda p: len(p.parts))
        repo = manifests[0].parent
        main_js = (repo / "game/src/main.js").read_text(encoding="utf-8")
        self.assertIn("systems", main_js)
        self.assertNotIn("SKELETON", main_js)
        self.assertIn("./src/main.js",
                      (repo / "game/index.html").read_text(encoding="utf-8"))
        # 两个必备集成测试随包落总工程（静态门硬要求）。
        for rel in ("game/tests/integration/runtime_integration.test.mjs",
                    "game/tests/integration/main_dom_smoke.test.mjs"):
            self.assertTrue((repo / rel).is_file(), rel)
        # 收尾清单六组 -> declare -> QA-FINAL（mock 停在待验收，不 accept）。
        self.cmd("set_expected_groups", expected_groups=ALL_GROUPS)
        self.assertEqual(self.integration()["expected_groups"], ALL_GROUPS)
        self.assertEqual(self.integration()["expected_merged"], 6)
        self.cmd("declare_complete", declared_by="god",
                 audit_id="integ-test", note="six groups merged")
        self.cmd("run_qa_final", triggered_by="god", audit_id="integ-test-qa")
        self.assertEqual(self.integration()["state"],
                         "AWAITING_TOTAL_ACCEPTANCE")
        with self.assertRaises(Exception) as ctx:
            self.cmd("accept_total", approved_by="god", audit_id="integ-test-acc")
        self.assertIn("mock", (str(getattr(ctx.exception, "code", "")) +
                      str(getattr(ctx.exception, "message", ctx.exception))).lower())

    def test_revise_reject_from_qa_final_running(self):
        # 改版合入后自动 declare 停 QA_FINAL_RUNNING、本地 node 门判坏时，
        # revise 不必先 final 到 AWAITING：reject_total 直接可用（只拦
        # RELEASED），精确判责只重开联调组，上游五组不动；重产后可再合入。
        for gid in ALL_GROUPS:
            self.merge_group(gid)
        self.cmd("set_expected_groups", expected_groups=ALL_GROUPS)
        self.cmd("declare_complete", declared_by="god",
                 audit_id="integ-revise-test", note="six groups merged")
        self.assertEqual(self.integration()["state"], "QA_FINAL_RUNNING")
        head_before = self.integration()["head_commit_short"]
        res = self.cmd(
            "reject_total", rejected_by="god", actor="god",
            audit_id="integ-revise-test-reject",
            rejected_task_ids=["INTEG-RUNTIME"],
            reason="改版漏交集成测试文件，完整重交两个测试文件")
        self.assertEqual(
            (res.get("integration_action") or {}).get("status"), "REWORK")
        self.assertEqual(self.integration()["state"], "REWORK")
        for gid in ALL_GROUPS[:-1]:
            self.assertEqual(
                self.group(gid)["delivery"]["status"], "MILESTONE_ACTIVE", gid)
        self.assertNotEqual(
            (self.group(INTEG).get("delivery") or {}).get("status"),
            "MILESTONE_ACTIVE")
        # 重产 -> 候选 -> 交付 -> 接收（已派发，不再 dispatch）。
        self.produce_all(INTEG)
        self.cmd("candidate", INTEG)
        self.cmd("deliver", INTEG)
        self.cmd("receive", INTEG)
        delivery = self.group(INTEG)["delivery"]
        if delivery["status"] == "TECH_ACCEPTED":
            self.cmd("activate", INTEG, approved_by="human_director",
                     audit_id=f"audit-{uuid4().hex[:8]}")
            delivery = self.group(INTEG)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE")
        self.assertEqual(self.integration()["counts"]["merged"], 6)
        self.assertNotEqual(
            self.integration()["head_commit_short"], head_before)


class TestReferenceSlimming(unittest.TestCase):
    def test_collect_reference_json_summary_and_caps(self):
        import json as _json

        from execution_plane.integ_runtime import (
            _PER_FILE_CAP, _TOTAL_CAP, collect_reference,
        )

        with tempfile.TemporaryDirectory(prefix="se-integ-ref-") as tmp:
            repo = Path(tmp)
            (repo / "game/src/generated").mkdir(parents=True)
            (repo / "game/src/main.js").write_text("x" * 70000, encoding="utf-8")
            entries = [{
                "line_id": f"L{i}", "text": "t" * 300,
                "binds": {"state_id": "ST_X", "value": i},
                "when": {"event_trigger": {"event_id": "EVT_X"}},
                "file": "game/assets/a.png",
            } for i in range(500)]
            big = _json.dumps({"entries": entries})
            (repo / "game/src/generated/narrative_index.json").write_text(
                big, encoding="utf-8")
            ref = collect_reference(repo, "abc123")
            files = {f["path"]: f for f in ref["files"]}
            total = sum(len(f.get("text_excerpt") or "") for f in ref["files"])
            self.assertLessEqual(total, _TOTAL_CAP)
            # 总量封顶防超时（新通用预算 96000；旧整份 JSON 注入 110000 曾致 reasoning 失控）。
            self.assertEqual(_TOTAL_CAP, 96000)
            # JS 原文单文件封顶 64000（对齐 L2 QA 64K，覆盖最大写域文件 runtime_core）。
            self.assertEqual(_PER_FILE_CAP, 64000)
            self.assertEqual(len(files["game/src/main.js"]["text_excerpt"]), 64000)
            self.assertTrue(files["game/src/main.js"]["truncated"])
            # JSON 改结构摘要：远小于原文，binds/when/file 形状与计数保留。
            excerpt = files["game/src/generated/narrative_index.json"]["text_excerpt"]
            self.assertLess(len(excerpt), 2000)
            self.assertLess(len(excerpt), len(big) // 50)
            for needle in ("结构摘要", '"count":500', "binds", "when",
                           "event_trigger", "game/assets/a.png"):
                self.assertIn(needle, excerpt, needle)
            self.assertTrue(
                files["game/src/generated/narrative_index.json"]["truncated"])

    def test_collect_reference_all_write_domain_verbatim(self):
        # 改版整包重写回归（2026-12-17 head 5e05fac）：runtime_core 与
        # 两集成测试曾不在摘录/被截断，生产者凭记忆重产致破咒后
        # stage 3!==0。全部写域文件须原文全量进摘录、标 write_domain、
        # 不截断；module_binding 只进 JSON 摘要面。
        from execution_plane.integ_runtime import _TOTAL_CAP, collect_reference

        write_files = {
            "game/src/main.js": "m" * 4463,
            "game/index.html": '<script src="./src/main.js"></script>',
            "game/src/modules/input_handler.js": "i" * 1340,
            "game/src/modules/contract_registry.js": "c" * 3221,
            "game/src/modules/game_state.js": "g" * 1178,
            "game/src/modules/renderer.js": "r" * 3374,
            "game/src/modules/gdd-m01/runtime_core.js": "k" * 20350,
            "game/tests/integration/runtime_integration.test.mjs": "t" * 17203,
            "game/tests/integration/main_dom_smoke.test.mjs": "s" * 8745,
        }
        with tempfile.TemporaryDirectory(prefix="se-integ-ref-wd-") as tmp:
            repo = Path(tmp)
            for rel, text in write_files.items():
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            binding = repo / "game/src/modules/gdd-m01/module_binding.json"
            binding.write_text('{"module": "gdd-m01"}', encoding="utf-8")
            ref = collect_reference(repo, "5e05fac")
            files = {f["path"]: f for f in ref["files"]}
            for rel, text in write_files.items():
                entry = files[rel]
                self.assertEqual(entry["text_excerpt"], text, rel)
                self.assertTrue(entry.get("write_domain"), rel)
                self.assertNotIn("truncated", entry, rel)
            self.assertNotIn(
                "write_domain",
                files["game/src/modules/gdd-m01/module_binding.json"])
            total = sum(len(f.get("text_excerpt") or "") for f in ref["files"])
            self.assertLessEqual(total, _TOTAL_CAP)
            self.assertIn("逐字保留", ref["note"])


class TestResetAutorunRetries(ChainFixture):
    """重试上限死锁的正式出口：reset_autorun_retries 命令。"""

    def _fail_claim(self, gid, tid):
        """claim(autorun_retry) 后模拟模型超时失败，子项回 QUEUED。"""
        from types import SimpleNamespace

        from se_contracts.schemas import OrchestratorError

        item = self.group(gid)["items"][tid]
        self.cmd("claim", gid, task_id=tid, autorun_retry=True,
                 expected_revision=item["state_revision"])
        item = self.group(gid)["items"][tid]
        session = self.rt._sessions[PROJECT]
        bundle = self.rt._bundles[PROJECT]
        body = {
            "group_id": gid, "task_id": tid,
            "authorization_id": self.group(gid)["manifest"]["authorization_id"],
            "generation": item["claim"]["generation"],
            "claim_token": item["claim"]["token"],
        }
        calls = SimpleNamespace(last_error=None, count=1, cost=0.0)
        self.rt.service._record_ai_failure(
            session, bundle, "submit", body, calls,
            OrchestratorError("ERR_EXEC_AI_PROVIDER", "模型调用超时 300s"))

    def test_reset_unblocks_autorun_after_retry_cap(self):
        self.rt.config["autorun_max_item_retries"] = 2
        self.cmd("dispatch", BOOT)
        tid = "TECH-001"
        # 首 claim 非重试不计数；两次 autorun 重试 claim+超时 -> 计数 2。
        item = self.group(BOOT)["items"][tid]
        self.cmd("claim", BOOT, task_id=tid,
                 expected_revision=item["state_revision"])
        item = self.group(BOOT)["items"][tid]
        from types import SimpleNamespace

        from se_contracts.schemas import OrchestratorError

        body = {
            "group_id": BOOT, "task_id": tid,
            "authorization_id": self.group(BOOT)["manifest"]["authorization_id"],
            "generation": item["claim"]["generation"],
            "claim_token": item["claim"]["token"],
        }
        self.rt.service._record_ai_failure(
            self.rt._sessions[PROJECT], self.rt._bundles[PROJECT],
            "submit", body, SimpleNamespace(last_error=None, count=1, cost=0.0),
            OrchestratorError("ERR_EXEC_AI_PROVIDER", "模型调用超时 300s"))
        self._fail_claim(BOOT, tid)
        self._fail_claim(BOOT, tid)
        item = self.group(BOOT)["items"][tid]
        # NO_VERDICT 三态（2026-12-21）：机器超时不计返工/重试计数，
        # 连败 3 次挂起待人工，不打回生产者。
        self.assertEqual(item["state"], "WAITING_DISPOSITION")
        self.assertEqual(item["autorun_retry_count"], 0)
        self.assertEqual(item["machine_failure_streak"], 3)
        self.assertEqual(item["blocking"]["kind"], "no_verdict")
        self.assertTrue(item.get("last_ai_error"))
        # 挂起期间 autorun 不推进、不烧轮次。
        out = self.rt.autorun_group(PROJECT, group_id=BOOT, max_workers=1)
        self.assertEqual(
            self.group(BOOT)["items"][tid]["machine_failure_streak"], 3)
        # 正式命令重置（人工出口）：解挂、连败清零、last_ai_error 摘除、留痕。
        self.cmd("reset_autorun_retries", BOOT, task_id=tid,
                 reason="新一轮脚本运行/模型配置变更，正式重置")
        item = self.group(BOOT)["items"][tid]
        self.assertEqual(item["state"], "QUEUED")
        self.assertEqual(item["autorun_retry_count"], 0)
        self.assertEqual(item["machine_failure_streak"], 0)
        self.assertNotIn("last_ai_error", item)
        self.assertEqual(
            item["autorun_retry_resets"][-1]["previous_machine_failure_streak"], 3)
        self.assertIn("模型配置变更",
                      item["autorun_retry_resets"][-1]["reason"])
        # 重置后 autorun 可继续 claim 并推进（mock 生产）。
        out = self.rt.autorun_group(PROJECT, group_id=BOOT, max_workers=1)
        self.assertNotIn("连续失败已达自动重试上限",
                         out["stopped_reason"] or "")
        self.assertTrue(out["steps"])
        self.assertNotEqual(self.group(BOOT)["items"][tid]["state"], "QUEUED")

    def test_reset_guards(self):
        self.cmd("dispatch", BOOT)
        tid = "TECH-001"
        # 计数为 0 不许重置。
        with self.assertRaises(Exception) as ctx:
            self.cmd("reset_autorun_retries", BOOT, task_id=tid, reason="x")
        self.assertIn("无需重置", str(getattr(ctx.exception, "message", ctx.exception)))
        # 无 reason 不许重置（先制造计数 1）。
        item = self.group(BOOT)["items"][tid]
        self.cmd("claim", BOOT, task_id=tid,
                 expected_revision=item["state_revision"])
        item = self.group(BOOT)["items"][tid]
        from types import SimpleNamespace

        from se_contracts.schemas import OrchestratorError

        body = {
            "group_id": BOOT, "task_id": tid,
            "authorization_id": self.group(BOOT)["manifest"]["authorization_id"],
            "generation": item["claim"]["generation"],
            "claim_token": item["claim"]["token"],
        }
        self.rt.service._record_ai_failure(
            self.rt._sessions[PROJECT], self.rt._bundles[PROJECT],
            "submit", body, SimpleNamespace(last_error=None, count=1, cost=0.0),
            OrchestratorError("ERR_EXEC_AI_PROVIDER", "模型调用超时 300s"))
        self._fail_claim(BOOT, tid)
        # 机器失败不计 autorun_retry_count，只记连败 streak。
        self.assertEqual(self.group(BOOT)["items"][tid]["autorun_retry_count"], 0)
        self.assertEqual(self.group(BOOT)["items"][tid]["machine_failure_streak"], 2)
        with self.assertRaises(Exception):
            self.cmd("reset_autorun_retries", BOOT, task_id=tid, reason="  ")
        with self.assertRaises(Exception):
            self.cmd("reset_autorun_retries", BOOT, task_id="NOPE", reason="x")
        with self.assertRaises(Exception):
            self.cmd("reset_autorun_retries", BOOT, task_id=tid, reason="x",
                     expected_revision=999999)
        # 计数未被失败的重置尝试动过。
        self.assertEqual(self.group(BOOT)["items"][tid]["machine_failure_streak"], 2)


class TestExistingPlanExtension(ChainFixture):
    def test_new_group_adopted_without_freezing_dispatched(self):
        # 旧模板（五组）先派发并合入 BOOT，模拟 state5 已发布 plan。
        old_tpl = self.state_root.parent / "old_template.yaml"
        text = V2_TPL.read_text(encoding="utf-8")
        old_tpl.write_text(text.split("  # 正式运行时联调包")[0], encoding="utf-8")
        self.rt = _runtime(self.state_root, template=old_tpl)
        self.merge_group(BOOT)
        plan_groups = [g["group_id"] for g in self.snapshot()["plan"]["groups"]]
        self.assertEqual(plan_groups, ALL_GROUPS[:-1])
        # 换新模板（六组）重开同一 state：纯增组被采用，不冻结。
        self.rt = _runtime(self.state_root)
        snap = self.snapshot()
        self.assertFalse(snap["plan"]["error"], snap["plan"]["error"])
        self.assertEqual([g["group_id"] for g in snap["plan"]["groups"]],
                         ALL_GROUPS)
        self.assertIsNotNone(self.group(BOOT))  # 已派发组原样保留
        self.assertEqual(
            self.group(BOOT)["delivery"]["status"], "MILESTONE_ACTIVE")
        # 后续组照常派发合入（plan 扩展已落盘）。
        self.merge_group(M01_CORE)
        self.assertEqual(self.integration()["counts"]["merged"], 2)


class GodotDerivedTerminalStaticGateTest(unittest.TestCase):
    def test_godot_derived_se_state_passes_with_merged_system_declaration_texts(self) -> None:
        from execution_plane.integ_runtime import static_violations

        decl_path = "game/src/systems/sys-001/sys-001_system.json"
        decl_text = json.dumps({
            "req_id": "SYS-001",
            "inputs": ["IN_PUSH_DOOR"],
            "states": ["ST_GAME_STATE"],
            "events": ["EVT_GAME_WON"],
            "initial_state": {"ST_GAME_STATE": "playing"},
            "transitions": [
                {"on_input": "IN_PUSH_DOOR", "set_state": {"ST_GAME_STATE": "won"}, "emit_events": ["EVT_GAME_WON"]}
            ],
        })
        files = [
            {"path": "game/project.godot", "text": 'config_version=5\n[application]\nrun/main_scene="res://scenes/main.tscn"\n'},
            {"path": "game/scenes/main.tscn", "text": '[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://src/main.gd" id="1"]\n[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n'},
            {"path": "game/src/main.gd", "text": (
                'extends Node2D\n'
                'const RuleRuntime = preload("res://tools/rule_runtime.gd")\n'
                'var se_state: String = "playing"\n'
                'var _state: Dictionary = {"ST_GAME_STATE": "playing"}\n'
                'var _rt = null\n'
                'func _ready() -> void:\n'
                '    var spec = JSON.parse_string(FileAccess.get_file_as_string("res://src/systems/sys-001/sys-001_system.json"))\n'
                '    _rt = RuleRuntime.new().create_runtime(spec)\n'
                '    _state = _rt.init()\n'
                'func se_drive(action: String) -> void:\n'
                '    if action == "finish":\n'
                '        var out = _rt.step(_state, {"input": "IN_PUSH_DOOR"})\n'
                '        _state = out["state"]\n'
                '        se_state = str(_state.get("ST_GAME_STATE", "playing"))\n'
            )},
            {"path": "game/tests/integration/runtime_integration.gd", "text": (
                'extends SceneTree\n'
                'const RuleRuntime = preload("res://tools/rule_runtime.gd")\n'
                'func _init() -> void:\n'
                '    var raw = FileAccess.get_file_as_string("res://src/systems/sys-001/sys-001_system.json")\n'
                '    var spec = JSON.parse_string(raw)\n'
                '    var rt = RuleRuntime.new().create_runtime(spec)\n'
                '    var st = rt.init()\n'
                '    assert(st.get("ST_GAME_STATE") == "playing")\n'
                '    quit(0)\n'
            )},
        ]
        # Passing merged *_system.json texts resolves the ST_GAME_STATE -> won Catch-22 cleanly!
        viols_ok = static_violations(
            files,
            system_declarations=[decl_path],
            engine="godot4-2d",
            existing_paths=[decl_path],
            existing_declaration_texts={decl_path: decl_text},
        )
        self.assertEqual(viols_ok, [])

        # Without terminal set_state in the declaration, the gate MUST still fail!
        decl_no_win = json.dumps({
            "req_id": "SYS-001",
            "transitions": [{"on_input": "IN_PUSH_DOOR", "set_state": {"ST_GAME_STATE": "playing"}}],
        })
        viols_bad = static_violations(
            files,
            system_declarations=[decl_path],
            engine="godot4-2d",
            existing_paths=[decl_path],
            existing_declaration_texts={decl_path: decl_no_win},
        )
        self.assertTrue(any("缺终局状态 won/lost" in v for v in viols_bad), viols_bad)

    def test_l2_contract_grounding_injects_workdir_system_declaration_texts(self) -> None:
        from se_contracts.level2_qa import evaluate_l2_contract_grounding
        from se_contracts.schemas import TaskKind, TaskRecord

        decl_rel = "game/src/systems/sys-001/sys-001_system.json"
        decl_text = json.dumps({
            "req_id": "SYS-001",
            "inputs": ["IN_PUSH_DOOR"],
            "states": ["ST_GAME_STATE"],
            "events": ["EVT_GAME_WON"],
            "initial_state": {"ST_GAME_STATE": "playing"},
            "transitions": [
                {"on_input": "IN_PUSH_DOOR", "set_state": {"ST_GAME_STATE": "won"}, "emit_events": ["EVT_GAME_WON"]}
            ],
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "game/src/systems/sys-001").mkdir(parents=True)
            (root / decl_rel).write_text(decl_text, encoding="utf-8")
            (root / "game/scenes").mkdir(parents=True)
            (root / "game/scripts").mkdir(parents=True)
            (root / "game/tests/integration").mkdir(parents=True)
            (root / "game/project.godot").write_text(
                'config_version=5\n[application]\nrun/main_scene="res://scenes/main.tscn"\n',
                encoding="utf-8",
            )
            (root / "game/scenes/main.tscn").write_text(
                '[gd_scene load_steps=2 format=3]\n'
                '[ext_resource type="Script" path="res://src/main.gd" id="1"]\n'
                '[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n',
                encoding="utf-8",
            )
            (root / "game/scripts/runtime_core.gd").write_text(
                'extends RefCounted\n'
                'const RuleRuntime = preload("res://tools/rule_runtime.gd")\n'
                'var shared_state: Dictionary = {"ST_GAME_STATE": "playing"}\n'
                'var _rt = null\n'
                'func load_specs() -> void:\n'
                '    var spec = JSON.parse_string(FileAccess.get_file_as_string("res://src/systems/sys-001/sys-001_system.json"))\n'
                '    _rt = RuleRuntime.new().create_runtime(spec)\n'
                '    shared_state = _rt.init()\n'
                'func get_se_state() -> String:\n'
                '    return str(shared_state.get("ST_GAME_STATE", "playing"))\n'
                'func drive_finish() -> void:\n'
                '    shared_state = _rt.step(shared_state, {"input": "IN_PUSH_DOOR"})["state"]\n',
                encoding="utf-8",
            )
            (root / "game/src/main.gd").write_text(
                'extends Node2D\n'
                'const RuntimeCore = preload("res://scripts/runtime_core.gd")\n'
                'var se_state: String = "playing"\n'
                'var _core = null\n'
                'func _ready() -> void:\n'
                '    _core = RuntimeCore.new()\n'
                '    _core.load_specs()\n'
                'func se_drive(action: String) -> void:\n'
                '    if action == "finish":\n'
                '        _core.drive_finish()\n'
                '    var next_se: String = _core.get_se_state()\n'
                '    se_state = next_se\n',
                encoding="utf-8",
            )
            (root / "game/tests/integration/runtime_integration.gd").write_text(
                'extends SceneTree\n'
                'const RuleRuntime = preload("res://tools/rule_runtime.gd")\n'
                'func _init() -> void:\n'
                '    var spec = JSON.parse_string(FileAccess.get_file_as_string("res://src/systems/sys-001/sys-001_system.json"))\n'
                '    var rt = RuleRuntime.new().create_runtime(spec)\n'
                '    assert(rt.init().get("ST_GAME_STATE") == "playing")\n'
                '    quit(0)\n',
                encoding="utf-8",
            )
            task = TaskRecord(
                task_id="INTEG-RUNTIME",
                kind=TaskKind.SYS,
                title="运行时联调",
                dev_stage="DEV_STAGE_3",
                role="ROLE_SYS",
            )
            ctx = {
                "output_contract": {"engine_plugin_id": "godot4-2d"},
                "integ_params": {"system_req_ids": ["SYS-001"]},
            }
            candidate_files = [
                "game/project.godot",
                "game/scenes/main.tscn",
                "game/scripts/runtime_core.gd",
                "game/src/main.gd",
                "game/tests/integration/runtime_integration.gd",
            ]
            res = evaluate_l2_contract_grounding(task, ctx, root, candidate_files)
            self.assertEqual(res["violations"], [], res)
            self.assertEqual(res["precheck"]["runtime_static_violations"], [], res)

    def test_godot_direct_static_create_runtime_call_is_rejected(self) -> None:
        from execution_plane.integ_runtime import static_violations

        decl_path = "game/src/systems/sys-001/sys-001_system.json"
        decl_text = json.dumps({
            "req_id": "SYS-001",
            "transitions": [{"on_input": "IN_PUSH_DOOR", "set_state": {"ST_GAME_STATE": "won"}}],
        })
        files = [
            {"path": "game/project.godot", "text": 'config_version=5\n[application]\nrun/main_scene="res://scenes/main.tscn"\n'},
            {"path": "game/scenes/main.tscn", "text": '[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://src/main.gd" id="1"]\n[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n'},
            {"path": "game/src/main.gd", "text": (
                'extends Node2D\n'
                'const RuleRuntime = preload("res://tools/rule_runtime.gd")\n'
                'var se_state: String = "playing"\n'
                'var _state: Dictionary = {"ST_GAME_STATE": "playing"}\n'
                'func se_drive(action: String) -> void:\n'
                '    if action == "finish":\n'
                '        var rt = RuleRuntime.create_runtime({})\n'
                '        _state = rt.step(_state, {"input": "IN_PUSH_DOOR"})["state"]\n'
                '        se_state = str(_state.get("ST_GAME_STATE", "playing"))\n'
            )},
            {"path": "game/tests/integration/runtime_integration.gd", "text": (
                'extends SceneTree\n'
                'func _init() -> void:\n'
                '    var _raw = FileAccess.get_file_as_string("res://src/systems/sys-001/sys-001_system.json")\n'
                '    quit(0)\n'
            )},
        ]
        viols = static_violations(
            files,
            system_declarations=[decl_path],
            engine="godot4-2d",
            existing_paths=[decl_path],
            existing_declaration_texts={decl_path: decl_text},
        )
        self.assertTrue(any("RuleRuntime.new().create_runtime" in v for v in viols), viols)

    def test_build_smoke_fails_when_godot_exits_zero_with_script_parse_error(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        from se_contracts.integration_workspace import WorkspaceManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "game").mkdir()
            mgr = WorkspaceManager(
                workspace_root=root,
                state_root=root,
                evidence_log_writer=lambda pid, name, txt: f"logs/{name}",
            )
            fake_session = SimpleNamespace(
                project_id="p1",
                spec_version="v1",
                tech_profile=SimpleNamespace(
                    runtime_harness={
                        "build": "godot4 --headless --path . --editor --quit",
                        "unit_test": "godot4 --headless --path . --script res://tools/run_unit_tests.gd",
                    }
                ),
            )
            fake_proc = SimpleNamespace(
                returncode=0,
                stdout="Godot Engine v4.7.2",
                stderr='SCRIPT ERROR: Parse Error: Could not preload resource script "res://scripts/feedback_resolver.gd".\nERROR: Failed to load script "res://src/main.gd" with error "Parse error".',
            )
            with patch("se_contracts.integration_workspace.run_configured_command", return_value=fake_proc):
                ok, rec, _ = mgr.run_build_and_smoke(
                    fake_session,
                    target_dir=root,
                    stage="TOTAL_MERGE",
                    target_id="TG-INTEG-RUNTIME",
                    attempt=1,
                    is_mock_mode=False,
                    force_run=True,
                    require_both=True,
                )
            self.assertFalse(ok)
            self.assertEqual(rec.result, "FAIL")
            self.assertIn("godot script error", str(rec.evidence.get("error", "")))


if __name__ == "__main__":
    unittest.main()

"""Item 35 regression tests.

1. ``INTEG-RUNTIME-AC4`` (HTML5 + Godot parity) and the L2 QA review prompt
   distinguish JSON metadata/explanation notes (non-runtime text) from real
   unimplemented placeholders, and state the single-package write-scope
   boundary without relaxing full-project ``QA-FINAL``.
2. Deterministic single-package L2 QA guard:
   - a FAIL finding pointing at a real upstream read-only file outside this
     group's write scope and outside the package's declared changed paths is
     diverted into ``cross_scope_upstream_findings`` (audit retained) instead
     of dead-looping the current group;
   - mixed findings still REJECT the current group, but failure detail and
     producer feedback only contain in-scope defects (upstream noise removed);
   - path normalization (``res://``, ``:line``, ``::symbol``, missing path,
     hallucinated path, current-group suspect, directory/exact scope) never
     mis-passes a blocking finding;
   - full-project ``QA-FINAL`` is NOT relaxed: any repo file FAIL still blocks
     release.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from execution_plane import integ_runtime
from execution_plane._service_produce import _extract_total_rejection_feedback
from execution_plane._service_review import build_item_diagnostic_summary
from execution_plane._service_total import _ServiceTotalMixin
from execution_plane.total_verify import run_l2_group_reviews
from se_contracts import integ_runtime_contract as l2_contract
from se_contracts.level2_qa import (
    L2_PLACEHOLDER_SEMANTICS_GUIDANCE,
    L2_SINGLE_PACKAGE_SCOPE_GUIDANCE,
    build_l2_review_messages,
    classify_single_package_l2_finding,
    normalize_l2_failing_path,
)
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)
from tests.test_total_merger import (
    BOOT,
    M01_CORE,
    PROJECT,
    SPEC,
    DirectMergerFixture,
    _as_dict,
    _get,
    _status,
)


def _l1_json() -> dict:
    return Level1Report(
        passed=True, failed_checks=[], manual_required=[], details={}
    ).model_dump(mode="json")


def _write_files(root: Path, rels) -> None:
    for rel, text in dict(rels).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


class Ac4AndL2PromptSemanticsTest(unittest.TestCase):
    def test_ac4_distinguishes_metadata_notes_for_both_engines(self) -> None:
        def table(ids):
            return NS(stage_deliverables=[NS(req_id=item) for item in ids])

        bundle = NS(
            system_requirements=table(["SYS-101"]),
            narrative_requirements=table(["NAR-007"]),
            art_requirements=table([]),
            audio_requirements=table([]),
            gdd_index=NS(modules=[NS(gdd_id="GDD-M01")]),
        )
        for engine in ("html5-web", "godot4-2d"):
            session = NS(
                tech_profile=NS(engine_plugin_id=engine),
                tasks={},
                state_events=NS(states=[], events=[], inputs=[]),
            )
            params = l2_contract.integ_params(session, bundle)
            self.assertEqual(
                l2_contract.acceptance_criteria_for(params),
                integ_runtime.acceptance_criteria_for(params),
                engine,
            )
            acs = integ_runtime.acceptance_criteria_for(params)
            ac4 = next(
                item["text"] for item in acs
                if item["ac_id"] == "INTEG-RUNTIME-AC4"
            )
            for needle in (
                "本组写域",
                "运行时代码",
                "场景",
                "测试文件",
                "未实现占位符",
                "SKELETON",
                "placeholder",
                "TODO",
                "FIXME",
                "演示假数据",
                "上游只读",
                "note",
                "comment",
                "description",
                "非运行时渲染文本",
                "占位",
            ):
                self.assertIn(needle, ac4, (engine, needle))

    def test_l2_review_prompt_has_two_general_constraints_and_scope_payload(self) -> None:
        task = TaskRecord(
            task_id="INTEG-RUNTIME",
            title="运行时联调",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/main.js", "game/index.html"],
        )
        ctx = {
            "acceptance_criteria": [
                {"ac_id": "INTEG-RUNTIME-AC4", "text": "无骨架残留。"},
            ],
            "requirement": {"task_id": "INTEG-RUNTIME", "title": "运行时联调"},
            "output_contract": {
                "engine_plugin_id": "html5-web",
                "required_files": ["game/src/main.js", "game/index.html"],
            },
        }
        with tempfile.TemporaryDirectory(prefix="item35-prompt-") as tmp:
            workdir = Path(tmp)
            _write_files(workdir, {
                "game/src/main.js": "export const ok = true;\n",
                "game/index.html": '<script type="module" src="./src/main.js"></script>\n',
            })
            messages = build_l2_review_messages(
                task,
                ctx,
                Level1Report(passed=True),
                workdir,
                ["game/src/main.js", "game/index.html"],
                candidate_files=["game/src/main.js", "game/index.html"],
            )
            prompt = messages[0]["content"]
            self.assertIn(L2_PLACEHOLDER_SEMANTICS_GUIDANCE, prompt)
            self.assertIn(L2_SINGLE_PACKAGE_SCOPE_GUIDANCE, prompt)
            for needle in (
                "note/comment/description",
                "非运行时渲染文本",
                "TODO/FIXME",
                "single_package_scope",
                "changed_paths",
                "failing_symbol_or_path",
                "suspect_upstream_task_id",
                "QA-FINAL",
            ):
                self.assertIn(needle, prompt, needle)
            self.assertNotIn("single_package_scope", json.loads(messages[1]["content"]))

            scope = {
                "review_mode": "single_package",
                "group_id": "TG-INTEG-RUNTIME",
                "task_ids": ["INTEG-RUNTIME"],
                "write_scope": ["game/src/modules/", "game/src/main.js"],
                "changed_paths": ["game/src/main.js"],
                "readonly_managed_paths": [
                    "game/src/generated/narrative_index.json",
                ],
            }
            scoped = build_l2_review_messages(
                task,
                ctx,
                Level1Report(passed=True),
                workdir,
                ["game/src/main.js"],
                candidate_files=["game/src/main.js"],
                review_scope=scope,
            )
            payload = json.loads(scoped[1]["content"])
            self.assertEqual(payload.get("single_package_scope"), scope)

    def test_static_residue_ignores_json_metadata_notes_but_flags_runtime_placeholder(self) -> None:
        files = [
            {"path": "game/src/main.js", "text": (
                "import { createRuntime } from './platform/rule_runtime.mjs';\n"
                "export { createRuntime };\n"
                "const btn = typeof document !== 'undefined' && document.querySelector"
                " ? document.querySelector('[data-testid=\"game-start\"]') : null;\n"
                "const stateNode = typeof document !== 'undefined' && document.querySelector"
                " ? document.querySelector('[data-testid=\"game-state\"]') : null;\n"
                "let progress = 0;\n"
                "if (btn && stateNode) {\n"
                "  btn.addEventListener('click', () => {\n"
                "    progress += 1;\n"
                "    stateNode.dataset.gameState = progress >= 1 ? 'won' : 'playing';\n"
                "  });\n"
                "}\n"
            )},
            {"path": "game/index.html", "text": (
                '<!doctype html><html><body>'
                '<button data-testid="game-start" type="button">开始</button>'
                '<output data-testid="game-state" data-game-state="playing"></output>'
                '<script type="module" src="./src/main.js"></script>'
                '</body></html>'
            )},
            {"path": "game/tests/integration/runtime_integration.test.mjs",
             "text": "console.log('ok');\n"},
            {"path": "game/tests/integration/main_dom_smoke.test.mjs",
             "text": "console.log('ok');\n"},
        ]
        meta = list(files)
        meta.append({
            "path": "game/src/modules/gdd-m01/index.json",
            "text": json.dumps({
                "entries": [{
                    "id": "E1",
                    "note": "进入危险区时的一声嘶鸣，非台词，仅音效字幕占位禁用于界面",
                    "text": "正常玩家文案",
                }],
            }, ensure_ascii=False),
        })
        self.assertEqual(
            integ_runtime.static_violations(meta, system_declarations=[]),
            [],
        )
        visible = list(files)
        visible.append({
            "path": "game/src/modules/gdd-m01/index.json",
            "text": json.dumps({"entries": [{"id": "E1", "text": "占位文案"}]},
                               ensure_ascii=False),
        })
        violations = integ_runtime.static_violations(visible, system_declarations=[])
        self.assertTrue(
            any("index.json" in v and "占位" in v for v in violations),
            violations,
        )


class CrossScopeClassifierBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="item35-classify-")
        self.addCleanup(self._tmp.cleanup)
        self.workdir = Path(self._tmp.name)
        _write_files(self.workdir, {
            "game/src/generated/narrative_index.json": json.dumps(
                {"entries": [{"line_id": "L1", "note": "占位禁用于界面"}]},
                ensure_ascii=False,
            ),
            "game/src/main.gd": "extends Node2D\n",
            "game/scripts/helper.gd": "extends RefCounted\n",
            "game/scenes/main.tscn": "[gd_scene format=3]\n",
            "game/tests/integration/runtime_integration.gd": "extends SceneTree\n",
            "game/src/main.js": "export {};\n",
            "game/src/modules/m01/core.js": "export const x = 1;\n",
        })

    def _classify(self, value, *, suspect=None, engine="godot4-2d",
                  changed=None, write_scope=None, published_plan=None,
                  defect_type="IMPLEMENTATION", category="OTHER"):
        scope = (
            list(integ_runtime.runtime_write_scope(engine))
            if write_scope is None else list(write_scope)
        )
        finding = VerifyFinding(
            ac_id="INTEG-RUNTIME-AC4",
            result="FAIL",
            defect_type=defect_type,
            evidence="finding evidence",
            fix_hint="finding fix hint",
            suspect_upstream_task_id=suspect,
            failing_symbol_or_path=value,
            failure_category=category,
        )
        return classify_single_package_l2_finding(
            finding,
            workdir=self.workdir,
            group_write_scope=scope,
            package_changed_paths=changed or ["game/src/main.gd"],
            group_task_ids={"INTEG-RUNTIME"},
            current_group_id="TG-INTEG-RUNTIME",
            published_plan=published_plan,
        )

    def test_cross_scope_upstream_file_with_owner_group(self) -> None:
        plan = {"groups": {
            "TG-INTEG-RUNTIME": {
                "group_id": "TG-INTEG-RUNTIME",
                "task_ids": ["INTEG-RUNTIME"],
                "item_policies": {
                    "INTEG-RUNTIME": {
                        "write_scope": list(integ_runtime.GODOT_WRITE_SCOPE),
                    },
                },
            },
            "TG-M03": {
                "group_id": "TG-M03",
                "group_kind": "production",
                "task_ids": ["NAR-COPY-GUIDE"],
                "item_policies": {
                    "NAR-COPY-GUIDE": {
                        "write_scope": ["game/data/narrative/nar-copy-guide/"],
                    },
                },
            },
        }}
        result = self._classify(
            "game/src/generated/narrative_index.json",
            suspect="NAR-COPY-GUIDE",
            published_plan=plan,
        )
        self.assertTrue(result["cross_scope_upstream"], result)
        self.assertEqual(result["reason"], "cross_scope_upstream")
        self.assertEqual(result["failing_path"], "game/src/generated/narrative_index.json")
        self.assertEqual(result["owner_group_id"], "TG-M03")
        record = result["record"]
        for key in (
            "ac_id", "failing_symbol_or_path", "failing_path",
            "suspect_upstream_task_id", "owner_group_id", "evidence", "fix_hint",
        ):
            self.assertIn(key, record)
        self.assertEqual(record["owner_group_id"], "TG-M03")
        self.assertEqual(record["failing_symbol_or_path"],
                         "game/src/generated/narrative_index.json")

    def test_path_normalization_never_mispasses_in_scope_or_missing_paths(self) -> None:
        # res:// + :line maps to real Godot repo path in write scope -> blocking.
        res_result = self._classify(
            "res://src/main.gd:42", changed=["game/src/main.gd"],
        )
        self.assertFalse(res_result["cross_scope_upstream"], res_result)
        self.assertEqual(res_result["failing_path"], "game/src/main.gd")
        self.assertEqual(res_result["reason"], "in_current_group_scope")
        self.assertEqual(
            normalize_l2_failing_path("res://src/main.gd:42", self.workdir),
            "game/src/main.gd",
        )
        # directory write scope + ::symbol suffix -> blocking.
        sym_result = self._classify(
            "game/scripts/helper.gd::foo", changed=["game/src/main.gd"],
        )
        self.assertFalse(sym_result["cross_scope_upstream"], sym_result)
        self.assertEqual(sym_result["failing_path"], "game/scripts/helper.gd")
        self.assertEqual(sym_result["reason"], "in_current_group_scope")
        # Exact file / directory scope and changed-path coverage.
        self.assertFalse(self._classify(
            r"game\scripts\helper.gd:7", changed=["game/src/main.gd"],
        )["cross_scope_upstream"])
        self.assertFalse(self._classify(
            "game/scenes/main.tscn", changed=["game/src/main.gd"],
        )["cross_scope_upstream"])
        self.assertFalse(self._classify(
            "game/src/main.js", engine="html5-web",
            changed=["game/src/main.js"],
        )["cross_scope_upstream"])
        self.assertFalse(self._classify(
            "game/src/modules/m01/core.js", engine="html5-web",
            changed=["game/src/main.js"],
        )["cross_scope_upstream"])
        # Missing / unknown / hallucinated paths and current-group suspect stay FAIL.
        for value, extra in (
            (None, {}),
            ("", {}),
            ("game/src/generated/missing_unknown.json", {}),
            ("free text symbol prose", {}),
            ("game/src/generated/narrative_index.json",
             {"suspect": "INTEG-RUNTIME"}),
            ("game/src/generated/narrative_index.json",
             {"defect_type": "REQUIREMENT_DEFECT"}),
        ):
            result = self._classify(value, **extra)
            self.assertFalse(result["cross_scope_upstream"], (value, result))
            self.assertIsNone(result["record"])

    def test_group_review_boundary_cases_stay_blocking(self) -> None:
        task = TaskRecord(
            task_id="INTEG-RUNTIME",
            title="运行时联调",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=[],
            writable_paths=list(integ_runtime.GODOT_WRITE_SCOPE),
        )
        session = NS(
            tasks={"INTEG-RUNTIME": task},
            demo_faults={},
            tech_profile=NS(engine_plugin_id="godot4-2d"),
        )
        group_entry = {
            "group_id": "TG-INTEG-RUNTIME",
            "group_kind": "integration",
            "task_ids": ["INTEG-RUNTIME"],
            "item_policies": {
                "INTEG-RUNTIME": {
                    "task_id": "INTEG-RUNTIME",
                    "write_scope": list(integ_runtime.GODOT_WRITE_SCOPE),
                },
            },
        }
        artifacts = {"INTEG-RUNTIME": {"files": [
            {"path": "game/src/main.gd"},
            {"path": "game/scripts/helper.gd"},
            {"path": "game/tests/integration/runtime_integration.gd"},
        ]}}
        for raw_path in (
            "res://src/main.gd:42",
            "game/scripts/helper.gd::foo",
            None,
            "game/src/generated/missing_unknown.json",
        ):
            report = Level2Report(
                decision="FAIL",
                reviewer_model="qa-primary",
                findings=[VerifyFinding(
                    ac_id="INTEG-RUNTIME-AC4",
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence="in-scope or unverifiable defect",
                    failing_symbol_or_path=raw_path,
                )],
            )
            with patch(
                "execution_plane.total_verify.run_level2_qa",
                return_value=report,
            ):
                result = run_l2_group_reviews(
                    session,
                    None,
                    group_entry,
                    artifacts,
                    self.workdir,
                    {"INTEG-RUNTIME": _l1_json()},
                    is_mock_mode=False,
                    qa_config={},
                )
            self.assertTrue(result["failures"], (raw_path, result))
            self.assertEqual(result["cross_scope_upstream_findings"], [],
                             (raw_path, result))


class GroupReviewAggregationTest(unittest.TestCase):
    def test_all_cross_scope_findings_pass_with_audit_record(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item35-group-") as tmp:
            workdir = Path(tmp)
            _write_files(workdir, {
                "game/src/generated/narrative_index.json": json.dumps(
                    {"entries": [{
                        "line_id": "NCG-008",
                        "note": "进入危险区时的一声嘶鸣，非台词，仅音效字幕占位禁用于界面",
                    }]}, ensure_ascii=False,
                ),
                "game/src/main.gd": "extends Node2D\n",
                "game/scripts/helper.gd": "extends RefCounted\n",
                "game/tests/integration/runtime_integration.gd": "extends SceneTree\n",
            })
            task = TaskRecord(
                task_id="INTEG-RUNTIME",
                title="运行时联调",
                kind=TaskKind.SYS,
                dev_stage="DEV_STAGE_3",
                role="ROLE_TECH_LEAD",
                priority="P0",
                depends_on=[],
                writable_paths=list(integ_runtime.GODOT_WRITE_SCOPE),
            )
            session = NS(
                tasks={"INTEG-RUNTIME": task},
                demo_faults={},
                tech_profile=NS(engine_plugin_id="godot4-2d"),
            )
            group_entry = {
                "group_id": "TG-INTEG-RUNTIME",
                "group_kind": "integration",
                "task_ids": ["INTEG-RUNTIME"],
                "item_policies": {
                    "INTEG-RUNTIME": {
                        "task_id": "INTEG-RUNTIME",
                        "write_scope": list(integ_runtime.GODOT_WRITE_SCOPE),
                    },
                },
            }
            artifacts = {"INTEG-RUNTIME": {"files": [
                {"path": "game/src/main.gd"},
                {"path": "game/scripts/helper.gd"},
                {"path": "game/tests/integration/runtime_integration.gd"},
            ]}}
            report = Level2Report(
                decision="FAIL",
                reviewer_model="qa-primary",
                findings=[VerifyFinding(
                    ac_id="INTEG-RUNTIME-AC4",
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    failure_category="OTHER",
                    evidence="候选产物 game/src/generated/narrative_index.json 的 note 含占位字样",
                    fix_hint="在上游叙事索引源中移除 note 占位字样并重新生成",
                    failing_symbol_or_path="game/src/generated/narrative_index.json",
                    suspect_upstream_task_id="NAR-COPY-GUIDE",
                )],
            )
            with patch(
                "execution_plane.total_verify.run_level2_qa",
                return_value=report,
            ) as qa_mock:
                result = run_l2_group_reviews(
                    session,
                    None,
                    group_entry,
                    artifacts,
                    workdir,
                    {"INTEG-RUNTIME": _l1_json()},
                    is_mock_mode=False,
                    qa_config={},
                    extra_review_files=["game/src/generated/narrative_index.json"],
                )
            self.assertEqual(result["failures"], [], result)
            self.assertEqual(result["errors"], {}, result)
            self.assertEqual(len(result["cross_scope_upstream_findings"]), 1)
            record = result["cross_scope_upstream_findings"][0]
            for key in (
                "task_id", "ac_id", "failing_symbol_or_path", "failing_path",
                "suspect_upstream_task_id", "owner_group_id", "evidence", "fix_hint",
            ):
                self.assertIn(key, record)
            self.assertEqual(record["task_id"], "INTEG-RUNTIME")
            self.assertEqual(record["ac_id"], "INTEG-RUNTIME-AC4")
            self.assertEqual(
                record["failing_path"], "game/src/generated/narrative_index.json"
            )
            self.assertEqual(record["suspect_upstream_task_id"], "NAR-COPY-GUIDE")
            rep = result["reports"]["INTEG-RUNTIME"]
            self.assertEqual(rep["decision"], "PASS")
            self.assertEqual(rep["original_decision"], "FAIL")
            self.assertTrue(rep["findings"][0]["cross_scope_upstream"])
            scope = qa_mock.call_args.kwargs["review_scope"]
            self.assertEqual(scope["review_mode"], "single_package")
            self.assertNotIn(
                "game/src/generated/narrative_index.json", scope["changed_paths"]
            )
            self.assertIn("game/src/main.gd", scope["changed_paths"])
            self.assertIn(
                "game/src/generated/narrative_index.json",
                scope["readonly_managed_paths"],
            )


class CrossScopeMergeIntegrationTest(DirectMergerFixture):
    def test_cross_scope_only_merges_and_audits(self) -> None:
        self.driver.merger.release_plan_provider = (
            lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}}
        )
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        upstream_evidence = (
            "候选产物 game/src/generated/narrative_index.json 的 note "
            "仅音效字幕占位禁用于界面"
        )

        def fake_qa(task, ctx, l1, bundle, workdir, **kwargs):
            return Level2Report(
                decision="FAIL",
                reviewer_model="mock-qa",
                findings=[VerifyFinding(
                    ac_id=f"{task.task_id}-AC4",
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    failure_category="OTHER",
                    evidence=upstream_evidence,
                    fix_hint="在上游叙事索引源中移除该 note 的“占位”字样并重新生成",
                    failing_symbol_or_path="game/src/generated/narrative_index.json",
                    suspect_upstream_task_id="NAR-COPY-GUIDE",
                )],
            )

        pkg = self.factory.build(M01_CORE)
        with patch("execution_plane.total_verify.run_level2_qa", side_effect=fake_qa):
            receipt = self.driver.merge(pkg)
        self.assertEqual(_status(receipt), "MERGED", _as_dict(receipt))
        data = _as_dict(receipt)
        cross = data.get("cross_scope_upstream_findings") or []
        self.assertTrue(cross, data)
        record = cross[0]
        for key in (
            "ac_id", "failing_symbol_or_path", "failing_path",
            "suspect_upstream_task_id", "owner_group_id", "evidence", "fix_hint",
        ):
            self.assertIn(key, record)
        self.assertEqual(
            record["failing_path"], "game/src/generated/narrative_index.json"
        )
        self.assertEqual(record["suspect_upstream_task_id"], "NAR-COPY-GUIDE")
        l2_reports = data.get("l2_reports") or {}
        for tid in ("SYS-001", "NAR-001"):
            rep = l2_reports.get(tid) or {}
            self.assertEqual(rep.get("decision"), "PASS", (tid, rep))
            self.assertEqual(rep.get("original_decision"), "FAIL", (tid, rep))
            self.assertTrue(rep.get("cross_scope_upstream_findings"), (tid, rep))
            self.assertTrue(
                any(f.get("cross_scope_upstream")
                    for f in (rep.get("findings") or [])),
                (tid, rep),
            )
        events = self.driver.merger.recent_events(PROJECT, SPEC, limit=30)
        merged_events = [
            event for event in events
            if "total_package_merged" in str(event.get("event_type", ""))
            and (event.get("payload") or {}).get("group_id") == M01_CORE
        ]
        self.assertTrue(merged_events, events)
        payload = merged_events[-1].get("payload") or {}
        self.assertTrue(payload.get("cross_scope_upstream_findings"), payload)
        verification = data.get("verification") or []
        l2_checks = [
            check for check in verification
            if isinstance(check, dict) and check.get("check_id") == "L2.QA"
        ]
        self.assertTrue(l2_checks, verification)
        self.assertTrue(
            (l2_checks[-1].get("evidence") or {}).get(
                "cross_scope_upstream_findings"
            ),
            l2_checks[-1],
        )

    def test_mixed_cross_scope_and_in_scope_rejects_with_clean_feedback(self) -> None:
        self.driver.merger.release_plan_provider = (
            lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}}
        )
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        head_before = self.driver.head()
        upstream_key = "UPSTREAM_NOTE_NOISE_TOKEN"
        in_scope_key = "IN_SCOPE_MAIN_DEFECT_TOKEN"

        def fake_qa(task, ctx, l1, bundle, workdir, **kwargs):
            upstream = VerifyFinding(
                ac_id=f"{task.task_id}-AC4",
                result="FAIL",
                defect_type="IMPLEMENTATION",
                failure_category="OTHER",
                evidence=f"{upstream_key} note 占位禁用于界面",
                fix_hint="上游叙事索引移除占位说明",
                failing_symbol_or_path="game/src/generated/narrative_index.json",
                suspect_upstream_task_id="NAR-COPY-GUIDE",
            )
            if task.task_id == "SYS-001":
                in_scope = VerifyFinding(
                    ac_id="SYS-001-AC5",
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    failure_category="OTHER",
                    evidence=in_scope_key,
                    fix_hint="修复本组系统声明实现",
                    failing_symbol_or_path="game/src/systems/sys-001/sys-001_system.json",
                )
                findings = [upstream, in_scope]
            else:
                findings = [upstream]
            return Level2Report(
                decision="FAIL", reviewer_model="mock-qa", findings=findings,
            )

        with patch("execution_plane.total_verify.run_level2_qa", side_effect=fake_qa):
            receipt = self.driver.merge(self.factory.build(M01_CORE))
        self.assertEqual(_status(receipt), "REJECTED", _as_dict(receipt))
        data = _as_dict(receipt)
        failure = data.get("failure") or {}
        self.assertEqual(failure.get("code"), "E8_L2_QA_FAILED")
        evidence = failure.get("evidence") or {}
        self.assertIn(in_scope_key, failure.get("detail") or "")
        self.assertNotIn(upstream_key, failure.get("detail") or "")
        self.assertTrue(
            any(in_scope_key in str(item) for item in evidence.get("l2_failures") or [])
        )
        self.assertFalse(
            any(upstream_key in str(item) for item in evidence.get("l2_failures") or [])
        )
        flat_findings = json.dumps(evidence.get("findings") or [], ensure_ascii=False)
        self.assertIn(in_scope_key, flat_findings)
        self.assertNotIn(upstream_key, flat_findings)
        self.assertTrue(evidence.get("cross_scope_upstream_findings"))
        l2_reports = evidence.get("l2_reports") or {}
        nar_findings = (l2_reports.get("NAR-001") or {}).get("findings") or []
        self.assertTrue(any(f.get("cross_scope_upstream") for f in nar_findings))
        sys_rep = l2_reports.get("SYS-001") or {}
        self.assertEqual(sys_rep.get("decision"), "FAIL")
        # Producer feedback + diagnostics only carry the current-group defect.
        feedback = "\n".join(_extract_total_rejection_feedback(
            {"failure": failure}, is_integ_runtime=True
        ))
        self.assertIn(in_scope_key, feedback)
        self.assertNotIn(upstream_key, feedback)
        summary = build_item_diagnostic_summary(
            {"task_id": "SYS-001", "versions": []},
            group_rejection={"status": "TECH_REJECTED", "failure": failure},
        )
        joined = " ".join(summary.get("failed_highlights") or []) + " " + str(
            summary.get("headline_zh") or ""
        )
        self.assertNotIn(upstream_key, joined)
        # Rework attribution ignores the cross-scope audit list.
        mixin = _ServiceTotalMixin()
        group = {
            "state_revision": 2,
            "candidate": {
                "candidate_id": "cand-m01",
                "package_sha256": "p" * 64,
                "items": {
                    "SYS-001": {
                        "files": ["game/src/systems/sys-001/sys-001_system.json"],
                    },
                    "NAR-001": {
                        "files": ["game/data/narrative/nar-001/index.yaml"],
                    },
                },
            },
            "delivery": {"managed_outputs": [], "verification": []},
        }
        proposal = mixin._total_rework_proposal(group, {"verification": []}, failure)
        self.assertEqual(proposal.get("scope"), "item")
        self.assertEqual(proposal.get("target_task_id"), "SYS-001")
        self.assertNotIn("NAR-COPY-GUIDE", json.dumps(proposal, ensure_ascii=False))
        self.assertEqual(self.driver.head(), head_before)


class QaFinalFullProjectNotRelaxedTest(DirectMergerFixture):
    def test_qa_final_still_blocks_on_cross_scope_repo_file_failure(self) -> None:
        merger = self.driver.merger
        merger.release_plan_provider = (
            lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}}
        )
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        self.assert_merged(self.driver.merge(self.factory.build(M01_CORE)), M01_CORE)
        merger.declare_complete(PROJECT, SPEC, declared_by="human_director")
        upstream_key = "QA_FINAL_CROSS_SCOPE_BLOCK_TOKEN"
        fail_report = Level2Report(
            decision="FAIL",
            reviewer_model="qa-primary",
            findings=[VerifyFinding(
                ac_id="QA-FINAL-AC4",
                result="FAIL",
                defect_type="IMPLEMENTATION",
                failure_category="OTHER",
                evidence=upstream_key,
                fix_hint="上游叙事索引移除占位说明并重新生成",
                failing_symbol_or_path="game/src/generated/narrative_index.json",
                suspect_upstream_task_id="NAR-COPY-GUIDE",
            )],
        )
        with patch(
            "execution_plane.total_merger.run_level2_qa",
            return_value=fail_report,
        ):
            report = merger.run_qa_final(
                PROJECT, SPEC, triggered_by="human_director"
            )
        data = _as_dict(report)
        self.assertFalse(data.get("passed"), data)
        self.assertIn("l2_qa_not_passed", data.get("blocking_reasons") or [], data)
        self.assertIs(data.get("release_eligible"), False)
        l2 = data.get("l2_report") or {}
        findings = l2.get("findings") or []
        self.assertTrue(
            any(upstream_key in str(f.get("evidence") or "") for f in findings),
            l2,
        )
        self.assertFalse(
            any(isinstance(f, dict) and f.get("cross_scope_upstream")
                for f in findings)
        )
        self.assertNotIn("cross_scope_upstream_findings", l2)


if __name__ == "__main__":
    unittest.main()

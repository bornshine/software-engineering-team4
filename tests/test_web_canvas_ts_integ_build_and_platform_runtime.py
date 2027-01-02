"""Regression tests for web-canvas-ts INTEG build, platform runtime, QA summary and runtime scope.

Covers:
1. Deterministic web-canvas-ts TECH scaffold build.mjs is byte-idempotent and replay.test passes.
2. A taken-over real INTEG main.js (no GENERATED_HEADER / no createGameHost) is preserved by
   build.mjs and accepted by the two-phase replay.test.
3. WebCanvasTsPlugin.inject_harness and inject_authoritative_replay_harness both provision
   game/tools/rule_runtime.mjs + game/src/platform/rule_runtime.mjs + html5_media_runtime.mjs.
4. INTEG-RUNTIME write scope has a single source of truth and rejects managed files.
5. QaFinalReport.summary projects structured L2 QA findings/notes/model/decision/summary.
6. level2_qa deterministic contract gate deduplicates findings by (ac_id, category, path).
7. e8_receiver bootstrap injects harness before writing contracts and cleans build caches.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from engine_plugins.builtin.web_canvas_ts.plugin import WebCanvasTsPlugin
from orchestrator import e8_receiver
from se_contracts import integ_runtime_contract as integ_contract
from se_contracts import release_plan
from se_contracts.deliverable_specs import validate_tech_substantive_outputs
from se_contracts.harness_bootstrap import (
    inject_authoritative_replay_harness,
    inject_rule_runtime_assets,
)
from se_contracts.integration import QaFinalReport
from se_contracts.level2_qa import _apply_l2_contract_gate
from se_contracts.schemas import Level2Report, TaskKind, TaskRecord, VerifyFinding
from se_contracts.tech_scaffold import build_deterministic_web_tech_scaffold

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""

PLATFORM_RUNTIME_RELS = (
    "game/tools/rule_runtime.mjs",
    "game/src/platform/rule_runtime.mjs",
    "game/src/platform/html5_media_runtime.mjs",
)


def _minimal_scaffold_inputs():
    session = NS(
        project_id="ship-arena",
        spec_version="v1.0.0",
        tech_profile=NS(engine_plugin_id="web-canvas-ts", runtime_harness={}),
        state_events=NS(
            states=[NS(id="ST_HP", value_type="int", default=3, owner_req="SYS-001")],
            events=[NS(id="EVT_HIT", owner_req="SYS-001")],
            inputs=[NS(id="IN_DODGE", req_id="SYS-001")],
            contract_sha256="a" * 64,
        ),
    )
    bundle = NS(
        manifest=NS(project_id="ship-arena", project_name="Ship Arena", spec_version="v1.0.0"),
        system_requirements=NS(stage_deliverables=[]),
        master_gdd_markdown="# Ship Arena\n\nDodge asteroids.\n",
    )
    ctx = {
        "writable_paths": ["game/"],
        "output_contract": {"engine_plugin_id": "web-canvas-ts", "required_files": []},
        "state_event_contract": {
            "states": [{"id": "ST_HP", "value_type": "int", "default": 3, "owner_req": "SYS-001"}],
            "events": [{"id": "EVT_HIT", "owner_req": "SYS-001"}],
            "inputs": [{"id": "IN_DODGE", "req_id": "SYS-001"}],
        },
    }
    return session, bundle, ctx


def _write_scaffold(ws: Path) -> None:
    session, bundle, ctx = _minimal_scaffold_inputs()
    scaffold = build_deterministic_web_tech_scaffold(session, bundle, ctx)
    for entry in scaffold["files"]:
        fp = ws / entry["path"]
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(entry["content"], encoding="utf-8", newline="\n")


def _run_node(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [NODE, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=40,
        check=False,
    )


@unittest.skipUnless(NODE, "需要 Node.js 执行真实 build/replay.test")
class WebCanvasTsBuildAndPlatformRuntimeTest(unittest.TestCase):
    def test_01_scaffold_build_is_byte_idempotent_and_replay_test_passes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="web_ts_build_") as tmp:
            ws = Path(tmp)
            _write_scaffold(ws)
            game = ws / "game"
            main_js = game / "src" / "main.js"
            before = main_js.read_bytes()
            build = _run_node(["tools/build.mjs"], game)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            self.assertEqual(main_js.read_bytes(), before)
            payload = json.loads(build.stdout.strip().splitlines()[-1])
            self.assertTrue(payload["passed"], payload)
            self.assertFalse(payload["preserved_existing_entry"], payload)
            self.assertEqual(payload["mode"], "generated-from-ts")
            test = _run_node(["--test", "tests/replay.test.mjs"], game)
            self.assertEqual(test.returncode, 0, test.stdout + test.stderr)

    def test_02_taken_over_integ_main_js_is_preserved_and_tested(self) -> None:
        with tempfile.TemporaryDirectory(prefix="web_ts_integ_") as tmp:
            ws = Path(tmp)
            _write_scaffold(ws)
            game = ws / "game"
            inject_rule_runtime_assets(ws)
            integ_main = (
                "// INTEG-RUNTIME entry (replaced scaffold; no GENERATED_HEADER)\n"
                'import { createRuntime } from "./platform/rule_runtime.mjs";\n'
                "export function createRuntimeCore(spec = { transitions: [] }) {\n"
                "  return createRuntime(spec);\n"
                "}\n"
                "export function startGame() {\n"
                "  return { started: true };\n"
                "}\n"
            )
            main_js = game / "src" / "main.js"
            main_js.write_text(integ_main, encoding="utf-8", newline="\n")
            before_sha = hashlib.sha256(main_js.read_bytes()).hexdigest()

            build = _run_node(["tools/build.mjs"], game)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            self.assertEqual(hashlib.sha256(main_js.read_bytes()).hexdigest(), before_sha)
            self.assertEqual(main_js.read_text(encoding="utf-8"), integ_main)
            payload = json.loads(build.stdout.strip().splitlines()[-1])
            self.assertTrue(payload["passed"], payload)
            self.assertTrue(payload["preserved_existing_entry"], payload)
            self.assertEqual(payload["mode"], "preserved-existing-entry")
            self.assertIn("preserved existing src/main.js", build.stderr)

            test = _run_node(["--test", "tests/replay.test.mjs"], game)
            self.assertEqual(test.returncode, 0, test.stdout + test.stderr)

    def test_03_plugin_and_harness_bootstrap_provision_platform_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="web_ts_plugin_") as tmp:
            root = Path(tmp)
            plugin_ws = root / "plugin"
            session = NS(
                project_id="ship-arena",
                tech_profile=NS(engine_plugin_id="web-canvas-ts", runtime_harness={}),
            )
            modified = WebCanvasTsPlugin().inject_harness(session, plugin_ws)
            self.assertEqual(modified, sorted(set(modified)))
            for rel in PLATFORM_RUNTIME_RELS:
                self.assertIn(rel, modified)
                self.assertTrue((plugin_ws / rel).is_file(), rel)
            self.assertEqual(
                (plugin_ws / "game/tools/rule_runtime.mjs").read_text(encoding="utf-8"),
                (ROOT / "se_contracts/templates/rule_runtime.mjs").read_text(encoding="utf-8"),
            )

            harness_ws = root / "harness"
            session2 = NS(
                project_id="ship-arena",
                tech_profile=NS(engine_plugin_id="web-canvas-ts", runtime_harness={}),
            )
            modified2 = inject_authoritative_replay_harness(session2, harness_ws)
            self.assertEqual(modified2, sorted(set(modified2)))
            for rel in PLATFORM_RUNTIME_RELS:
                self.assertIn(rel, modified2)
                self.assertTrue((harness_ws / rel).is_file(), rel)

            # Real Node ESM import of the injected platform runtime must succeed.
            probe = harness_ws / "game" / "_probe_runtime.mjs"
            probe.write_text(
                "import { createRuntime, canonInput } from './src/platform/rule_runtime.mjs';\n"
                "if (typeof createRuntime !== 'function' || typeof canonInput !== 'function') {\n"
                "  process.exit(2);\n"
                "}\n"
                "const rt = createRuntime({ transitions: [] });\n"
                "if (!rt || typeof rt.step !== 'function') process.exit(3);\n"
                "console.log('platform-runtime-ok');\n",
                encoding="utf-8",
            )
            proc = _run_node(["_probe_runtime.mjs"], harness_ws / "game")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("platform-runtime-ok", proc.stdout)


class WebCanvasTsEntryContractAndScopeTest(unittest.TestCase):
    def test_04_runtime_write_scope_is_single_source_and_rejects_managed_files(self) -> None:
        from execution_plane import integ_runtime

        expected = list(integ_contract.WRITE_SCOPE)
        self.assertEqual(list(release_plan.RUNTIME_SCOPE), expected)
        self.assertEqual(list(integ_runtime.WRITE_SCOPE), expected)
        self.assertEqual(integ_contract.runtime_write_scope("html5-web"), expected)
        self.assertEqual(list(release_plan.runtime_scope_for("html5-web")), expected)
        self.assertEqual(integ_runtime.runtime_write_scope("html5-web"), expected)
        self.assertEqual(
            list(release_plan.GODOT_RUNTIME_SCOPE), list(integ_contract.GODOT_WRITE_SCOPE))
        self.assertEqual(
            integ_runtime.runtime_write_scope("godot4-2d"), list(integ_contract.GODOT_WRITE_SCOPE))

        for path in (
            "game/src/modules/gdd-m01/module_binding.json",
            "game/src/systems/sys-001/sys-001_system.json",
            "game/src/generated/narrative_index.json",
        ):
            self.assertTrue(integ_contract.is_runtime_managed_forbidden(path), path)
            self.assertTrue(integ_runtime.is_runtime_managed_forbidden(path), path)
        self.assertFalse(integ_contract.is_runtime_managed_forbidden(
            "game/src/modules/gdd-m01/runtime_core.js"))

        bundle = NS(gdd_index=NS(modules=[NS(gdd_id="GDD-M01")]))
        session = NS(tasks={"INTEG-GDD-M01": NS(gdd_ref="GDD-M01")})
        narrowed = integ_contract.runtime_write_scope(
            "html5-web", bundle=bundle, session=session)
        self.assertIn("game/src/modules/gdd-m01/", narrowed)
        self.assertNotIn("game/src/modules/", narrowed)

    def test_04b_web_canvas_ts_rejects_ts_script_ref_but_allows_mock_marker(self) -> None:
        with tempfile.TemporaryDirectory(prefix="web_ts_entry_") as tmp:
            ws = Path(tmp)
            _write_scaffold(ws)
            game = ws / "game"
            index = game / "index.html"
            scaf_index = index.read_text(encoding="utf-8")
            # Non-mock production index referencing .ts must be rejected.
            index.write_text(
                scaf_index.replace("./src/main.js", "./src/main.ts"), encoding="utf-8")
            errors, _ = validate_tech_substantive_outputs("web-canvas-ts", ws, strict_audit=False)
            self.assertTrue(any("main.ts" in err and "./src/main.js" in err for err in errors), errors)
            errors_audit, _ = validate_tech_substantive_outputs("web-canvas-ts", ws, strict_audit=True)
            self.assertTrue(any("main.ts" in err for err in errors_audit), errors_audit)

            # Explicit MOCK PRODUCED artifact remains allowed for mock/debug tests.
            index.write_text(
                "<!-- MOCK PRODUCED — verification_mode=mock -->\n"
                '<!doctype html><html><body><script type="module" src="./src/main.ts"></script></body></html>\n',
                encoding="utf-8",
            )
            errors_mock, _ = validate_tech_substantive_outputs("web-canvas-ts", ws, strict_audit=True)
            self.assertEqual(errors_mock, [])


class QaFinalSummaryAndLevel2DedupTest(unittest.TestCase):
    def test_05_qa_final_summary_projects_l2_findings_notes_and_metadata(self) -> None:
        raw_findings = []
        for idx in range(30):
            raw_findings.append({
                "ac_id": f"AC-{idx}",
                "category": "WRITE_SCOPE",
                "severity": "blocker",
                "path": f"game/src/file_{idx}.js",
                "message": ("M" * 600) + str(idx),
                "evidence": "E" * 500,
                "suggested_fix": "F" * 500,
                "suspect_upstream_task_id": "SYS-001",
            })
        report = QaFinalReport(
            project_id="p",
            spec_version="v1.0.0",
            passed=False,
            l2_report={
                "reviewer_model": "qa-primary",
                "decision": "FAIL",
                "summary": "S" * 700,
                "notes": [f"note-{i}-" + ("N" * 350) for i in range(12)],
                "findings": raw_findings,
            },
        )
        summary = report.summary()
        for old_key in (
            "schema_version", "head_commit", "head_commit_short", "head_tree",
            "passed", "release_eligible", "verification_mode", "rework_generation",
            "blocking_reasons", "release_blockers", "verified_at", "l2_error",
        ):
            self.assertIn(old_key, summary)
        self.assertEqual(summary["reviewer_model"], "qa-primary")
        self.assertEqual(summary["l2_decision"], "FAIL")
        self.assertEqual(len(summary["l2_summary"]), 600)
        self.assertEqual(len(summary["l2_notes"]), 10)
        self.assertTrue(all(len(note) <= 300 for note in summary["l2_notes"]))
        self.assertEqual(len(summary["l2_findings"]), 25)
        finding = summary["l2_findings"][0]
        self.assertEqual(set(finding), {
            "ac_id", "category", "severity", "path", "detail",
            "evidence", "suggested_fix", "suspect_upstream_task_id",
        })
        self.assertEqual(finding["ac_id"], "AC-0")
        self.assertEqual(finding["category"], "WRITE_SCOPE")
        self.assertEqual(finding["severity"], "blocker")
        self.assertEqual(finding["path"], "game/src/file_0.js")
        self.assertEqual(len(finding["detail"]), 500)
        self.assertIn("M" * 50, finding["detail"])
        self.assertEqual(len(finding["evidence"]), 400)
        self.assertEqual(len(finding["suggested_fix"]), 400)
        self.assertEqual(finding["suspect_upstream_task_id"], "SYS-001")

        # Pydantic Level2Report input and string notes are projected too.
        model_report = Level2Report(
            decision="FAIL",
            reviewer_model="qa-model",
            findings=[VerifyFinding(
                ac_id="INTEG-RUNTIME-AC1",
                result="FAIL",
                defect_type="IMPLEMENTATION",
                failure_category="BUILD_OR_IMPORT",
                failing_symbol_or_path="game/src/main.js",
                evidence="llm evidence",
                fix_hint="fix it",
            )],
            notes="one note",
        )
        model_summary = QaFinalReport(
            project_id="p", spec_version="v1.0.0", l2_report=model_report).summary()
        self.assertEqual(model_summary["reviewer_model"], "qa-model")
        self.assertEqual(model_summary["l2_decision"], "FAIL")
        self.assertEqual(model_summary["l2_notes"], ["one note"])
        self.assertEqual(model_summary["l2_summary"], "")
        self.assertEqual(len(model_summary["l2_findings"]), 1)
        self.assertEqual(model_summary["l2_findings"][0]["category"], "BUILD_OR_IMPORT")
        self.assertEqual(model_summary["l2_findings"][0]["path"], "game/src/main.js")
        self.assertEqual(model_summary["l2_findings"][0]["detail"], "llm evidence")

        empty_summary = QaFinalReport(project_id="p", spec_version="v1.0.0").summary()
        self.assertIsNone(empty_summary["reviewer_model"])
        self.assertIsNone(empty_summary["l2_decision"])
        self.assertEqual(empty_summary["l2_summary"], "")
        self.assertEqual(empty_summary["l2_notes"], [])
        self.assertEqual(empty_summary["l2_findings"], [])

    def test_06_level2_contract_gate_dedupes_same_ac_id_and_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="l2_gate_dedup_") as tmp:
            work = Path(tmp)
            task = TaskRecord(
                task_id="INTEG-RUNTIME",
                title="运行时联调",
                kind=TaskKind.SYS,
                dev_stage="DEV_STAGE_3",
                role="ROLE_TECH_LEAD",
                priority="P0",
                depends_on=[],
                writable_paths=list(integ_contract.WRITE_SCOPE),
            )
            ctx = {
                "output_contract": {
                    "engine_plugin_id": "html5-web",
                    "required_files": ["game/src/main.js", "game/index.html"],
                },
                "acceptance_criteria": [
                    {"ac_id": "INTEG-RUNTIME-AC1", "text": "运行时入口真实接入。"},
                ],
                "integ_params": {"required_files": list(integ_contract.REQUIRED_FILES)},
                "requirement": {"task_id": "INTEG-RUNTIME"},
            }
            existing = VerifyFinding(
                ac_id="INTEG-RUNTIME-AC1",
                result="FAIL",
                defect_type="IMPLEMENTATION",
                failure_category="BUILD_OR_IMPORT",
                failing_symbol_or_path="game/src/main.js",
                evidence="LLM 已指出 main.js 缺失",
            )
            parsed = {
                "decision": "FAIL",
                "findings": [existing.model_dump(mode="json")],
                "contract_checks": {
                    "requirement_landed": True,
                    "runtime_entry_wired": True,
                    "declared_tests_present": True,
                    "key_code_visible": True,
                    "evidence": "QA 自述均通过。",
                },
                "notes": "",
            }
            decision, findings, _notes, gate = _apply_l2_contract_gate(
                task=task,
                ctx=ctx,
                workdir=work,
                candidate_files=[],
                excerpts=[],
                parsed=parsed,
                findings=[existing],
                decision="FAIL",
                acs=ctx["acceptance_criteria"],
            )
            self.assertEqual(decision, "FAIL")
            self.assertTrue(gate.get("violations"))
            same_ac = [
                f for f in findings if f.ac_id == "INTEG-RUNTIME-AC1" and f.result == "FAIL"
            ]
            self.assertEqual(len(same_ac), 1, [f.model_dump() for f in findings])
            self.assertIn("LLM 已指出", same_ac[0].evidence)
            self.assertIn("确定性门", same_ac[0].evidence)


class E8BootstrapOrderAndCleanupTest(unittest.TestCase):
    def test_07_bootstrap_injects_before_contracts_and_cleans_build_caches(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e8_boot_order_") as tmp:
            workdir = Path(tmp)
            calls: list[str] = []

            class _FakeManager:
                def write_contracts_to_main(self, session, *, workspace=None):
                    calls.append("contracts")
                    cdir = Path(workspace) / "contracts"
                    cdir.mkdir(parents=True, exist_ok=True)
                    (cdir / "tech_profile.yaml").write_text(
                        json.dumps(session.tech_profile.runtime_harness),
                        encoding="utf-8",
                    )

            session = NS(
                project_id="ship-arena",
                tech_profile=NS(
                    engine_plugin_id="web-canvas-ts",
                    runtime_harness={"scenario_replay": "old"},
                ),
            )

            def _fake_inject(sess, workspace):
                calls.append("inject")
                sess.tech_profile.runtime_harness = {"scenario_replay": "new"}
                target = Path(workspace) / "game/tools/rule_runtime.mjs"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("// runtime\n", encoding="utf-8")
                return ["game/tools/rule_runtime.mjs"]

            with patch.object(
                e8_receiver, "inject_authoritative_replay_harness", side_effect=_fake_inject
            ):
                files = e8_receiver._inject_bootstrap_harness(_FakeManager(), session, workdir)
            self.assertEqual(calls, ["inject", "contracts"])
            self.assertEqual(files, ["game/tools/rule_runtime.mjs"])
            self.assertIn("new", (workdir / "contracts/tech_profile.yaml").read_text(encoding="utf-8"))

            for rel in (
                ".godot/cache.bin",
                "game/.godot/cache.bin",
                "node_modules/pkg/index.js",
                "game/node_modules/pkg/index.js",
                "game/package-lock.json",
            ):
                fp = workdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("cache", encoding="utf-8")
            keep = workdir / "game/src/main.js"
            keep.parent.mkdir(parents=True, exist_ok=True)
            keep.write_text("export {};\n", encoding="utf-8")

            removed = e8_receiver._cleanup_build_caches(workdir)
            for rel in (
                ".godot",
                "game/.godot",
                "node_modules",
                "game/node_modules",
                "game/package-lock.json",
            ):
                self.assertFalse((workdir / rel).exists(), rel)
                self.assertIn(rel, removed)
            self.assertTrue(keep.is_file())


if __name__ == "__main__":
    unittest.main()

"""L2 QA grounding review & E8 harness-injection file-list consistency tests."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.verifier.level2_qa import (
    build_l2_review_messages,
    collect_artifact_excerpts,
    run_level2_qa,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
BOOT = "TG-BOOTSTRAP-TECH"


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


class TestL2QAGrounding(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="qa_grounding_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.task = TaskRecord(
            task_id="TECH-001",
            title="工程骨架",
            kind=TaskKind.TECH,
            dev_stage="DEV_STAGE_2",
            role="ROLE_TECH_DEV",
            req_id="TECH-001",
            priority="P0",
            depends_on=[],
            writable_paths=["game/"],
        )
        self.ctx = {
            "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "满足工程骨架验收"}],
            "attempt": 1,
        }
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.qa_config = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://qa.example/v1",
            "model": "qa-primary",
            "api_key": "sk-local-test",
            "vision": False,
            "timeout_sec": 25,
            "max_attempts": 1,
            "api_backoff": {"max_retries": 0, "base_sec": 0},
        }

    def _write(self, rel: str, text: str) -> str:
        path = self.workdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return rel

    def _run_api(self, changed_files: list[str], content: dict) -> Level2Report:
        with patch(
            "orchestrator.verifier.level2_qa.open_http_request",
            return_value=_FakeResponse(
                {"choices": [{"message": {"content": json.dumps(content, ensure_ascii=False)}}]}
            ),
        ):
            return run_level2_qa(
                self.task,
                self.ctx,
                self.l1,
                self.bundle,
                self.workdir,
                changed_files=changed_files,
                is_mock_mode=False,
                qa_config=self.qa_config,
            )

    def _fake_qa_response(self, evidence: str, *, decision: str = "FAIL") -> dict:
        return {
            "decision": decision,
            "findings": [
                {
                    "ac_id": "TECH-001-AC1",
                    "result": "FAIL",
                    "defect_type": "IMPLEMENTATION",
                    "evidence": evidence,
                    "requirement_quote": None,
                    "fix_hint": "修复后重交。",
                    "suspect_upstream_task_id": None,
                }
            ],
            "notes": "reviewed",
        }

    def test_art_review_scope_and_production(self):
        from execution_plane.service import ART_PRODUCTION_PROMPT

        self.assertIn("极简几何 SVG", ART_PRODUCTION_PROMPT)
        self.task.kind = TaskKind.ART
        prompt = build_l2_review_messages(
            self.task, self.ctx, self.l1, self.workdir, [], vision_enabled=False,
        )[0]["content"]
        for term in ("文件存在", "格式", "尺寸", "index.yaml", "req 覆盖", "状态变体", "REVIEW_REQUIRED"):
            self.assertIn(term, prompt)
        self.assertNotIn("风格违背", prompt)

    def test_art_subjective_rejection_is_review_only(self):
        path = self._write("game/icon.svg", "<svg/>")
        evidence = "尺寸正确，极简风格统一性不足，缺少负空间，视觉节奏混乱"
        response = self._fake_qa_response(evidence)
        self.assertEqual(self._run_api([path], response).decision, "FAIL")
        self.task.kind = TaskKind.ART
        report = self._run_api([path], response)
        self.assertEqual(report.decision, "PASS")
        self.assertEqual(report.findings[0].result, "PASS")
        self.assertIsNone(report.findings[0].defect_type)
        self.assertIn("REVIEW_REQUIRED", report.notes)
        self.assertIn(evidence, report.notes)
        self.assertEqual(self._run_api(["game/absent.svg"], response).decision, "FAIL")

    def test_art_objective_defects_still_block(self):
        self.task.kind = TaskKind.ART
        path = self._write("game/icon.svg", '<svg width="12"/>')
        defect = '尺寸错误，要求 24，实际 width="12"'
        response = self._fake_qa_response("视觉节奏不佳，缺少状态变体 pressed")
        self.assertEqual(self._run_api([path], response).decision, "FAIL")
        response = self._fake_qa_response("负空间不足，" + defect)
        self.assertEqual(self._run_api([path], response).decision, "FAIL")
        response = self._fake_qa_response("视觉节奏不佳")
        response["findings"].extend(self._fake_qa_response(defect)["findings"])
        report = self._run_api([path], response)
        self.assertEqual(report.decision, "FAIL")
        self.assertIn("REVIEW_REQUIRED", report.notes)

    def test_package_script_hallucination_is_discarded_against_excerpt(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "type": "module",
                    "private": True,
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs src/generated/canonical_replay.json",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        build_rel = self._write("game/tools/build_check.mjs", "// build check\n")
        evidence = (
            "[TECH-001] game/package.json 中声明了 `perf`、`saveload-check`、`preview`、`start` 四个脚本，"
            "分别指向 `tools/perf_probe.mjs`、`tools/save_load_check.mjs`、`tools/render_preview.mjs`、"
            "`tools/serve.mjs`，但这四个文件既不在 l1_report.changed_files 的 2 个产出文件中，也不在 "
            "artifact_excerpts 中。`game/tools/build_check.mjs` 自身第 4 项检查会校验 package.json scripts "
            "指向的本地 node 脚本必须存在，因此执行 `npm run build` 会因悬空脚本目标失败，工程骨架不可构建。"
        )
        rep = self._run_api([pkg_rel, build_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(rep.findings, rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertIn("[grounding]", rep.notes)
        self.assertIn("discarded_findings", rep.notes)
        self.assertIn("perf", rep.notes)

    def test_real_dangling_script_still_fails(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "type": "module",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "perf": "node tools/missing.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        build_rel = self._write("game/tools/build_check.mjs", "// build check\n")
        evidence = (
            "game/package.json 声明了 `perf` 脚本指向 `tools/missing.mjs`，"
            "但 `tools/missing.mjs` 不存在，也不在 changed_files 与 artifact_excerpts 中，构成真实悬空脚本。"
        )
        rep = self._run_api([pkg_rel, build_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())
        self.assertTrue(
            any("tools/missing.mjs" in f.evidence for f in rep.findings if f.result == "FAIL"),
            rep.model_dump(),
        )
        self.assertNotIn("discarded_findings", rep.notes)

    def test_real_code_defect_finding_still_fails(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export function createInitialState() { return { inspected: [] }; }\n"
            "export function validateSideEvidence(event) { return event.inspectedFragments.length > 0; }\n",
        )
        evidence = (
            "`game/src/systems/state_reducer.js` 中 `validateSideEvidence` 仅读取 `event.inspectedFragments`，"
            "未与已观察碎片集合比对，调用方可伪造前置，与 SYS-001-AC1 要求不符。"
        )
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())
        self.assertIn("validateSideEvidence", " ".join(f.evidence for f in rep.findings))
        self.assertNotIn("discarded_findings", rep.notes)

    def test_mixed_finding_drops_hallucinated_clause_keeps_real_defect(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export function validateSideEvidence(event) { return event.inspectedFragments.length > 0; }\n",
        )
        evidence = (
            "1) game/package.json 声明 scripts: perf/saveload-check/preview/start 分别指向 "
            "tools/perf_probe.mjs、tools/save_load_check.mjs、tools/render_preview.mjs、tools/serve.mjs，"
            "但 changed_files 与 artifact_excerpts 中均无这些文件，工程骨架悬空。"
            "2) game/src/systems/state_reducer.js 的 validateSideEvidence 只读取 event.inspectedFragments，"
            "未与系统实际观察状态比对，与 SYS-001-AC1 要求不符。"
        )
        rep = self._run_api([pkg_rel, code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        kept_evidence = " ".join(f.evidence for f in fail_findings)
        self.assertIn("state_reducer.js", kept_evidence)
        self.assertIn("validateSideEvidence", kept_evidence)
        self.assertNotIn("perf_probe.mjs", kept_evidence)
        self.assertIn("discarded_findings", rep.notes)

    def test_state_reducer_enum_value_defect_not_discarded_as_missing_file(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = {\n"
            "  ST_PROCESS_STAGE: 'NONE',\n"
            "  ST_VERIFIED_ANCHORS: [false, false, false, false, false],\n"
            "};\n",
        )
        evidence = (
            "但 state_reducer.js 中初始值为 \"ST_PROCESS_STAGE: 'NONE',\"，'NONE' 不在契约枚举内。"
        )
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        kept_evidence = " ".join(f.evidence for f in fail_findings)
        self.assertIn("state_reducer.js", kept_evidence)
        self.assertIn("ST_PROCESS_STAGE", kept_evidence)
        self.assertIn("不在契约枚举内", kept_evidence)
        self.assertNotIn("discarded_findings", rep.notes)

    def test_mixed_field_value_defect_and_hallucinated_package_scripts(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = {\n  ST_PROCESS_STAGE: 'NONE',\n};\n",
        )
        evidence = (
            "1) game/package.json 声明了 `perf`、`saveload-check` 两个脚本，分别指向 "
            "`tools/perf_probe.mjs`、`tools/save_load_check.mjs`，但 changed_files 与 "
            "artifact_excerpts 中均无这些文件，工程骨架悬空。"
            "2) 但 state_reducer.js 中初始值为 \"ST_PROCESS_STAGE: 'NONE',\"，'NONE' 不在契约枚举内。"
        )
        rep = self._run_api([pkg_rel, code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        kept_evidence = " ".join(f.evidence for f in fail_findings)
        self.assertIn("state_reducer.js", kept_evidence)
        self.assertIn("ST_PROCESS_STAGE", kept_evidence)
        self.assertIn("不在契约枚举内", kept_evidence)
        self.assertNotIn("perf_probe.mjs", kept_evidence)
        self.assertIn("discarded_findings", rep.notes)

    def test_filename_mention_without_missing_wording_is_not_discarded(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export function validateSideEvidence(event) { return event.inspectedFragments.length > 0; }\n",
        )
        evidence = (
            "game/src/systems/state_reducer.js 中 validateSideEvidence 仅检查 event.inspectedFragments 长度，"
            "未与已观察碎片集合比对，与 SYS-001-AC1 要求不符。"
        )
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        self.assertIn("validateSideEvidence", " ".join(f.evidence for f in fail_findings))
        self.assertNotIn("discarded_findings", rep.notes)

    def test_explicit_missing_file_claim_about_existing_file_is_discarded(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = { ST_PROCESS_STAGE: 'NONE' };\n",
        )
        evidence = "`game/src/systems/state_reducer.js` 不存在，未出现在 changed_files 中。"
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertIn("discarded_findings", rep.notes)
        self.assertIn("state_reducer.js", rep.notes)

    def test_literal_content_hallucination_is_discarded_against_excerpt(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = { ST_PROCESS_STAGE: 'NONE' };\n",
        )
        evidence = "`game/src/systems/state_reducer.js` 包含 \"NOT_A_REAL_TOKEN\"，与实现描述不符。"
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertIn("discarded_findings", rep.notes)

    def test_negative_script_claim_is_not_refuted_as_hallucination(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        evidence = "game/package.json 的 scripts 未包含 `perf` 脚本，无法执行性能验收。"
        rep = self._run_api([pkg_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())
        self.assertNotIn("discarded_findings", rep.notes)

    def test_prompt_requires_verbatim_excerpt_evidence(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "demo",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "perf": "node tools/missing.mjs",
                    },
                }
            )
            + "\n",
        )
        build_rel = self._write("game/tools/build_check.mjs", "// build\n")
        msgs = build_l2_review_messages(
            self.task,
            self.ctx,
            self.l1,
            self.workdir,
            [pkg_rel, build_rel],
            vision_enabled=False,
        )
        sys_prompt = msgs[0]["content"]
        self.assertIn("必须逐字引用 artifact_excerpts 或文件清单中的对应片段作为证据", sys_prompt)
        self.assertIn("无法在提供的摘录中直接看到的，只能写入 notes，不得作为 FAIL 依据", sys_prompt)
        self.assertIn("不得臆测未提供的文件内容", sys_prompt)
        payload = json.loads(msgs[1]["content"])
        checks = payload.get("deterministic_checks") or []
        by_script = {item["script"]: item for item in checks if item.get("package_json") == "game/package.json"}
        self.assertTrue(by_script["build"]["target_exists"], by_script)
        self.assertFalse(by_script["perf"]["target_exists"], by_script)
        self.assertIn("game/package.json", [item["path"] for item in payload["artifact_excerpts"]])


class TestE8HarnessInjectionConsistency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e8_injection_consistency_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _build_boot_delivery(self, auth_id: str) -> tuple[dict, dict]:
        files_raw = {
            "game/package.json": json.dumps(
                {
                    "name": PROJECT,
                    "version": "1.0.0",
                    "type": "module",
                    "private": True,
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            "game/index.html": "<!doctype html><html><body><script type=\"module\" src=\"./src/main.js\"></script></body></html>\n",
            "game/styles.css": "body { margin: 0; }\n",
            "game/src/main.js": "export const GAME_BOOT = true;\n" * 40,
            "game/tools/build_check.mjs": "console.log('delivery build');\n",
            "game/tools/run_smoke_tests.mjs": "console.log('delivery test');\n",
            "game/tools/scenario_replay.mjs": "console.log('delivery replay');\n",
        }
        entries = []
        file_hashes = {}
        for rel, text in files_raw.items():
            raw = text.encode("utf-8")
            sha = hashlib.sha256(raw).hexdigest()
            file_hashes[rel] = sha
            entries.append({"path": rel, "sha256": sha, "text": text})
        item_sha = stable_json_sha256(file_hashes)
        artifacts = {
            "TECH-001": {
                "artifact_id": "TECH-001",
                "version": 1,
                "sha256": item_sha,
                "files": entries,
            }
        }
        package = {
            "items": {"TECH-001": {"artifact_version": 1, "sha256": item_sha, "files": file_hashes}},
            "bindings": [],
            "baseline": "injection-consistency-baseline",
            "manifest_sha256": stable_json_sha256({"group_id": BOOT, "files": file_hashes}),
        }
        payload = {
            "group_id": BOOT,
            "authorization_id": auth_id,
            "candidate_id": "cand-boot-injection",
            "package_sha256": stable_json_sha256(package),
            "items": package["items"],
            "bindings": package["bindings"],
            "baseline": package["baseline"],
            "manifest_sha256": package["manifest_sha256"],
            "status": "DELIVERED",
        }
        return payload, artifacts

    def test_post_injection_qa_files_include_injected_tools_and_rewritten_package_json(self) -> None:
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        config = {
            "state_root": str(self.root / "state"),
            "workspace_root": str(self.root / "workspace"),
            "policy": {"max_attempts": 3, "human_spot_check": []},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
            "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        }
        engine = OrchestratorEngine(config, base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator")
        engine.load_project(FIXTURE, engine_plugin_id="html5-web")
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm", "engine_plugin_id": "html5-web"})
        engine.dispatch_ready_groups(PROJECT)
        auth_id = channel.sent_events[-1]["event"]["payload"]["authorization_id"]
        payload, artifacts = self._build_boot_delivery(auth_id)
        channel.push_from_execution(
            PROJECT, "v1.0.0", "task_package_delivered", payload, attachment={"artifacts": artifacts}
        )
        engine.sync_execution(PROJECT)

        captured: dict = {}

        def _fake_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
            changed = list(kwargs.get("changed_files") or [])
            excerpts, _ = collect_artifact_excerpts(workdir_arg, changed)
            messages = build_l2_review_messages(
                task, ctx, l1, workdir_arg, changed, vision_enabled=False
            )
            captured["changed_files"] = changed
            captured["l1_changed_files"] = list((l1.details or {}).get("changed_files") or [])
            captured["excerpts"] = excerpts
            captured["messages"] = messages
            return Level2Report(
                decision="PASS",
                reviewer_model="qa-primary",
                findings=[VerifyFinding(ac_id="TECH-001-AC1", result="PASS", evidence="ok")],
            )

        with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=_fake_qa):
            accepted = engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(accepted["verdict"], "TECH_ACCEPTED", accepted)
        injected_expected = {
            "game/package.json",
            "game/tools/scenario_replay.mjs",
            "game/tools/build_check.mjs",
            "game/tools/run_smoke_tests.mjs",
            "game/tools/perf_probe.mjs",
            "game/tools/save_load_check.mjs",
            "game/tools/render_preview.mjs",
            "game/tools/serve.mjs",
        }
        changed_set = set(captured["changed_files"])
        self.assertTrue(injected_expected.issubset(changed_set), sorted(injected_expected - changed_set))
        self.assertTrue(injected_expected.issubset(set(captured["l1_changed_files"])))
        excerpt_by_path = {item["path"]: item for item in captured["excerpts"]}
        self.assertTrue(injected_expected.issubset(set(excerpt_by_path)), sorted(set(excerpt_by_path)))
        pkg_excerpt = excerpt_by_path["game/package.json"]
        self.assertEqual(pkg_excerpt["kind"], "text")
        pkg_obj = json.loads(pkg_excerpt["content"])
        self.assertTrue(
            {"build", "test", "replay", "perf", "saveload-check", "preview", "start"}.issubset(
                set(pkg_obj["scripts"])
            ),
            pkg_obj,
        )
        payload_obj = json.loads(captured["messages"][1]["content"])
        checks = payload_obj.get("deterministic_checks") or []
        pkg_checks = [item for item in checks if item.get("package_json") == "game/package.json"]
        self.assertTrue(pkg_checks, checks)
        self.assertTrue(all(item.get("target_exists") for item in pkg_checks), pkg_checks)
        self.assertTrue(
            {"perf", "saveload-check", "preview", "start"}.issubset({item["script"] for item in pkg_checks}),
            pkg_checks,
        )


if __name__ == "__main__":
    unittest.main()

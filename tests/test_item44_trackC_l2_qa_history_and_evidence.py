"""Item44 TrackC regression tests:

- L2 QA excerpt priority (core code/stage declarations/frozen scenarios before docs/index/assets).
- L2 runtime_entry_files follows real index.html script refs (legacy main.ts not an entry).
- is_qa_transport_error classifies length/invalid_findings/format failures as machine failures.
- QA-FINAL append-only report history (multi-round queryable, old column stays latest, legacy backfill).
- Build/smoke log filenames unique across repeated attempts (legacy filename read compatibility).
- 4 build_item_diagnostic_summary call sites pass group_rejection.
- Lightweight integration projection preserves requirement_defects[:5] / cross_scope[:10].
- Read-only evidence-logs endpoints: whitelist/traversal/symlink/size-limit/redaction.
- /live-status suppresses rejected_packages for groups already in waiting_dispositions.
"""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from se_contracts import level2_qa as qa
from se_contracts.handoff import load_handoff_bundle
from se_contracts.integration_workspace import (
    WorkspaceManager,
    build_smoke_log_filename,
    legacy_build_smoke_log_filename,
)
from se_contracts.schemas import Level2Report, OrchestratorError, TaskStatus, VerifyFinding
from execution_plane import StandaloneExecutionRuntime
from execution_plane.server import (
    ExecutionRequestHandler,
    _EVIDENCE_LOG_MAX_BYTES,
    _normalize_autorun_guidance,
)
from execution_plane.total_store import TotalStore
from execution_plane._merger_helpers import is_qa_transport_error
from execution_plane._merger_qa_final import read_qa_final_history

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

MINI_TEMPLATE = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-LS-A
    checkpoint: TG-LS-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-LS-B
    checkpoint: TG-LS-B-M1
    items:
      - {task_id: SYS-002, rigidity: RIGID}
"""


class _MemoryConnection:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.sent = bytearray()

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self._data)

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _http_request(rt, method: str, path: str, body=None):
    raw_body = b""
    headers = ["Host: 127.0.0.1", "Connection: close"]
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers.extend([
            "Content-Type: application/json",
            f"Content-Length: {len(raw_body)}",
        ])
    req = (
        f"{method} {path} HTTP/1.1\r\n"
        + "\r\n".join(headers)
        + "\r\n\r\n"
    ).encode("utf-8") + raw_body
    conn = _MemoryConnection(req)
    server_obj = SimpleNamespace(runtime=rt)
    ExecutionRequestHandler(conn, ("127.0.0.1", 10000), server_obj)
    resp = HTTPResponse(_MemoryConnection(bytes(conn.sent)))
    resp.begin()
    payload = resp.read()
    parsed = None
    try:
        parsed = json.loads(payload.decode("utf-8")) if payload else None
    except Exception:
        parsed = None
    return resp.status, parsed, payload


def _capture_live_status(rt, project_id: str) -> dict:
    captured: dict = {}

    class _Handler:
        server = type("Srv", (), {"runtime": rt})()

        def _send_json(self, code: int, data: dict) -> None:
            captured["code"] = code
            captured["data"] = data

        def _send_error_json(self, code: int, err_code: str, msg: str, details=None) -> None:
            raise AssertionError(f"unexpected error {code} {err_code}: {msg}")

    ExecutionRequestHandler._live_status(_Handler(), project_id)
    assert captured.get("code") == 200
    return captured["data"]


def _new_runtime(test_case, *, with_handoff: bool = True):
    tmp = tempfile.TemporaryDirectory(prefix="item44c-rt-")
    test_case.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    tpl = root / "template.yaml"
    tpl.write_text(MINI_TEMPLATE, encoding="utf-8")
    rt = StandaloneExecutionRuntime(
        {
            "state_root": str(root / "state"),
            "execution_templates": [str(tpl)],
            "integration_owner": "execution",
            "execution_reconcile_interval_seconds": 0,
        },
        base_dir=ROOT,
        force_mock=True,
    )
    test_case.addCleanup(rt.close)
    if with_handoff:
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        sess = rt._sessions[PROJECT]
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
    return rt, root


class L2ExcerptPriorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="item44c-excerpt-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        files = {
            "game/index.html": (
                "<!doctype html><html><body><canvas id='c'></canvas>"
                "<script type='module' src='./src/main.js'></script></body></html>\n"
            ),
            "game/src/main.js": (
                "import { coreStep } from './modules/core.js';\n"
                + ("export function boot(){ return 1; }\n" * 400)
            ),
            "game/src/modules/core.js": (
                "export function coreStep(){ return 1; }\n" * 700
            ),
            "game/src/systems/sys-001/sys-001_system.json": json.dumps(
                {
                    "req_id": "SYS-001",
                    "initial_state": {"ST_GAME_PHASE": "READY"},
                    "transitions": [
                        {"on_input": "IN_START", "set_state": {"ST_GAME_PHASE": "PLAYING"}}
                    ],
                    "notes": "x" * 9000,
                },
                ensure_ascii=False,
                indent=2,
            ),
            "game/tests/scenarios/sys-001/index.yaml": (
                "schema_version: scenario/v1\nscenarios:\n"
                + ("  - id: SC-SYS001-01\n    steps: []\n" * 250)
            ),
            "game/src/generated/art_index.json": json.dumps(
                {"items": [{"id": f"ART-{i}", "desc": "y" * 400} for i in range(300)]}
            ),
            "game/assets/art/index.yaml": (
                "items:\n" + ("  - id: ART-X\n    description: " + "z" * 400 + "\n") * 200
            ),
            "docs/DESIGN.md": "# design\n" + ("long doc line " * 4000),
        }
        for rel, text in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.files = list(files)

    def test_core_modules_not_squeezed_by_docs_and_generated_indexes(self) -> None:
        budget = qa._l2_excerpt_budget(
            {
                "acceptance_criteria": [],
                "output_contract": {"required_files": []},
            },
            self.root,
            self.files,
        )
        self.assertEqual(budget["max_chars_per_file"], 64000)
        self.assertEqual(budget["max_total_chars"], 160000)
        excerpts, _ = qa.collect_artifact_excerpts(self.root, self.files, **budget)
        by_path = {e["path"]: e for e in excerpts}
        core = by_path["game/src/modules/core.js"]
        self.assertFalse(core["truncated"], core)
        self.assertGreaterEqual(core["excerpt_chars"], qa._L2_CORE_MODULE_MIN_EXCERPT_CHARS)
        self.assertGreaterEqual(core["excerpt_chars"], 22000)
        self.assertFalse(by_path["game/src/systems/sys-001/sys-001_system.json"]["truncated"])
        self.assertFalse(by_path["game/tests/scenarios/sys-001/index.yaml"]["truncated"])
        # docs/indexes get lower priority than core; total budget respected
        total_used = sum(int(e.get("excerpt_chars") or 0) for e in excerpts)
        self.assertLessEqual(total_used, budget["max_total_chars"] + 1000)
        self.assertTrue(
            by_path["game/src/generated/art_index.json"]["truncated"]
            or by_path["docs/DESIGN.md"]["truncated"]
        )

    def test_runtime_entry_files_exclude_legacy_main_ts(self) -> None:
        legacy_ts = self.root / "game/src/main.ts"
        legacy_ts.write_text(
            "// legacy scaffold entry\nexport const entry = 'playing';\n",
            encoding="utf-8",
        )
        manifest = self.files + ["game/src/main.ts"]
        ctx = {"acceptance_criteria": [], "output_contract": {"required_files": []}}
        task = SimpleNamespace(task_id="QA-FINAL", kind="TECH", req_id=None)
        gate = qa.evaluate_l2_contract_grounding(
            task, ctx, self.root, manifest
        )
        self.assertTrue(gate["gate_active"])
        self.assertIn("game/src/main.js", gate["runtime_entry_files"])
        self.assertIn("game/index.html", gate["runtime_entry_files"])
        self.assertNotIn("game/src/main.ts", gate["runtime_entry_files"])
        budget = qa._l2_excerpt_budget(ctx, self.root, manifest)
        self.assertIn("game/src/main.js", budget["priority_paths"])
        self.assertNotIn("game/src/main.ts", budget["priority_paths"])


class TransportClassificationTests(unittest.TestCase):
    def test_transport_and_format_machine_failures_are_true(self) -> None:
        cases = [
            {"details": {"reason": "length"}},
            {"details": {"reason": "empty_content"}},
            {"details": {"reason": "invalid_findings"}},
            {"details": {"reason": "invalid_model_json"}},
            {"details": {"reason": "response_error"}},
            {"details": {"reason": "evidence_incomplete"}},
            {"details": {"error_type": "qa_transport_error", "verdict": "NO_VERDICT"}},
            {"details": {"verdict": "NO_VERDICT"}},
            {"details": {"reason": "timeout"}},
            {"details": {"reason": "http_error", "upstream_status": 503}},
        ]
        for case in cases:
            self.assertTrue(is_qa_transport_error(case), case)
        for case in [
            {"details": {"reason": "http_error", "upstream_status": 400}},
            {"details": {"reason": "http_error", "upstream_status": 401}},
            None,
        ]:
            self.assertFalse(is_qa_transport_error(case), case)

    def test_qa_final_length_failure_is_no_verdict_not_product_reject(self) -> None:
        from tests.test_total_merger import (
            BOOT, M01_CORE, PROJECT as TPROJECT, SPEC as TSPEC, DirectMergerFixture, _as_dict,
        )

        class _T(DirectMergerFixture):
            def runTest(self):  # pragma: no cover - fixture only
                pass

        case = _T()
        case.setUp()
        try:
            case.driver.merger.release_plan_provider = (
                lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}}
            )
            case.assert_merged(case.driver.merge(case.factory.build(BOOT)), BOOT)
            case.assert_merged(case.driver.merge(case.factory.build(M01_CORE)), M01_CORE)
            case.driver.merger.declare_complete(
                TPROJECT, TSPEC, declared_by="human_director")
            err = OrchestratorError(
                "ERR_L2_QA_MODEL_FAILED", "L2 QA 输出被截断",
                {"reason": "length", "error_type": "qa_transport_error",
                 "verdict": "NO_VERDICT", "attempts": 1},
            )
            with patch("execution_plane.total_merger.run_level2_qa", side_effect=err):
                report = case.driver.merger.run_qa_final(
                    TPROJECT, TSPEC, triggered_by="human_director")
            data = _as_dict(report)
            self.assertEqual(data["verdict"], "NO_VERDICT", data)
            self.assertNotIn("l2_qa_not_passed", data["blocking_reasons"])
            self.assertIn("l2_qa_transport_failed", data["blocking_reasons"])
            self.assertEqual(data["l2_report"]["decision"], "SKIPPED")
        finally:
            case.tearDown()


class QaFinalHistoryTests(unittest.TestCase):
    def test_legacy_db_auto_creates_history_and_backfills_latest(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="item44c-hist-")
        self.addCleanup(tmp.cleanup)
        store = TotalStore(Path(tmp.name) / "exec.sqlite3")
        store.ensure_integration("proj-hist", "v1.0.0", str(Path(tmp.name) / "repo"))
        old_report = {
            "verdict": "NO_VERDICT",
            "passed": False,
            "rework_generation": 3,
            "head_commit": "a" * 40,
            "head_tree": "b" * 40,
            "verified_at": "2026-01-01T00:00:00Z",
            "blocking_reasons": ["real_entry_failed", "qa_final_no_verdict"],
        }
        store.update_integration("proj-hist", "v1.0.0", qa_final_report=old_report)
        history = read_qa_final_history(store, "proj-hist", "v1.0.0")
        self.assertEqual(len(history), 1, history)
        self.assertEqual(history[0]["round"], 1)
        self.assertEqual(history[0]["verdict"], "NO_VERDICT")
        self.assertEqual(history[0]["report"]["verdict"], "NO_VERDICT")
        with closing(sqlite3.connect(str(store.db_path))) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("total_qa_final_history", tables)

    def test_multi_round_reports_append_only_and_latest_column_preserved(self) -> None:
        from tests.test_total_merger import (
            BOOT, M01_CORE, PROJECT as TPROJECT, SPEC as TSPEC, DirectMergerFixture, _as_dict,
        )

        class _T(DirectMergerFixture):
            def runTest(self):  # pragma: no cover - fixture only
                pass

        case = _T()
        case.setUp()
        try:
            merger = case.driver.merger
            merger.release_plan_provider = (
                lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}}
            )
            case.assert_merged(case.driver.merge(case.factory.build(BOOT)), BOOT)
            case.assert_merged(case.driver.merge(case.factory.build(M01_CORE)), M01_CORE)
            merger.declare_complete(TPROJECT, TSPEC, declared_by="human_director")
            fail_rep = Level2Report(
                decision="FAIL",
                reviewer_model="mock",
                findings=[VerifyFinding(
                    ac_id="QA-FINAL-AC1", result="FAIL",
                    defect_type="IMPLEMENTATION", evidence="round one defect",
                    fix_hint="fix it",
                )],
                notes="round one notes",
            )
            with patch("execution_plane.total_merger.run_level2_qa", return_value=fail_rep):
                r1 = case.driver.merger.run_qa_final(
                    TPROJECT, TSPEC, triggered_by="human_director")
            self.assertEqual(_as_dict(r1)["verdict"], "REJECT")
            # Round 2 (same completion re-declared) passes.
            merger.declare_complete(TPROJECT, TSPEC, declared_by="human_director")
            r2 = merger.run_qa_final(TPROJECT, TSPEC, triggered_by="human_director")
            self.assertTrue(_as_dict(r2)["passed"])
            history = merger.qa_final_history(TPROJECT, TSPEC)
            self.assertEqual(len(history), 2, history)
            self.assertEqual(history[0]["verdict"], "REJECT")
            self.assertEqual(history[1]["verdict"], "PASS")
            self.assertNotEqual(history[0]["report_sha256"], history[1]["report_sha256"])
            self.assertTrue(
                "round one" in json.dumps(history[0]["report"], ensure_ascii=False)
                or history[0]["report"]["verdict"] == "REJECT"
            )
            # Old UI/API single column still returns latest report.
            row = merger.store.get_integration(TPROJECT, TSPEC) or {}
            latest = row.get("qa_final_report") or {}
            self.assertEqual(latest.get("verdict"), "PASS")
            self.assertTrue(latest.get("passed"))
            limited = read_qa_final_history(merger.store, TPROJECT, TSPEC, limit=1)
            self.assertEqual(len(limited), 1)
            self.assertEqual(limited[0]["verdict"], "PASS")
            self.assertEqual(read_qa_final_history(merger.store, TPROJECT, TSPEC, limit=0), [])
        finally:
            case.tearDown()


class LogNamingTests(unittest.TestCase):
    def test_repeated_attempt_logs_do_not_overwrite_and_legacy_name_readable(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="item44c-log-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        manager = WorkspaceManager(root / "workspace", root / "state")
        session = SimpleNamespace(
            project_id="proj-log",
            spec_version="v1.0.0",
            tech_profile=SimpleNamespace(runtime_harness={
                "build": "echo build-ok",
                "smoke": "echo smoke-ok",
            }),
        )
        target = root / "workdir"
        target.mkdir()
        fake_proc = SimpleNamespace(returncode=0, stdout="ok", stderr="")
        with patch("se_contracts.integration_workspace.run_configured_command",
                   return_value=fake_proc):
            ok1, rec1, log1 = manager.run_build_and_smoke(
                session, target_dir=target, stage="TOTAL_MERGE", target_id="TG-X",
                attempt=1, is_mock_mode=False, force_run=True, require_both=True,
            )
            ok2, rec2, log2 = manager.run_build_and_smoke(
                session, target_dir=target, stage="TOTAL_MERGE", target_id="TG-X",
                attempt=1, is_mock_mode=False, force_run=True, require_both=True,
            )
        self.assertTrue(ok1 and ok2)
        self.assertIsNotNone(log1)
        self.assertIsNotNone(log2)
        self.assertNotEqual(log1, log2)
        logs_dir = root / "state" / "proj-log" / "evidence" / "logs"
        self.assertTrue((logs_dir / Path(log1).name).is_file())
        self.assertTrue((logs_dir / Path(log2).name).is_file())
        self.assertIn("attempt1", log1)
        self.assertIn("_build_smoke.log", log1)
        # Legacy naming helper still matches historical filename shape.
        legacy_name = legacy_build_smoke_log_filename("TOTAL_MERGE", "TG-X", 1)
        self.assertEqual(legacy_name, "total_merge_TG-X_attempt1_build_smoke.log")
        new_name = build_smoke_log_filename("QA_FINAL_REPORT", "QA-FINAL", 2)
        self.assertTrue(new_name.startswith("qa_final_report_QA-FINAL_attempt2_"))
        self.assertTrue(new_name.endswith("_build_smoke.log"))


class EvidenceLogsAndVisibilityTests(unittest.TestCase):
    def test_evidence_logs_api_security_and_redaction(self) -> None:
        rt, root = _new_runtime(self, with_handoff=False)
        logs_dir = rt.state_root / "proj-logs" / "evidence" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        secret_text = "api_key=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ\nBearer tok-1234567890\n"
        (logs_dir / "build.log").write_text(secret_text, encoding="utf-8")
        (logs_dir / "legacy_attempt1_build_smoke.log").write_text(
            "legacy old log content\n", encoding="utf-8")
        (logs_dir / "evil.exe").write_text("not a log", encoding="utf-8")
        (logs_dir / "huge.log").write_bytes(b"a" * (_EVIDENCE_LOG_MAX_BYTES + 8))
        outside = rt.state_root / "proj-logs" / "secret.log"
        outside.write_text("outside secret file\n", encoding="utf-8")
        (logs_dir / "link.log").write_text("link target content", encoding="utf-8")

        # Listing shows whitelisted regular logs with sizes, excludes non-whitelist.
        status, data, _ = _http_request(
            rt, "GET", "/api/projects/proj-logs/evidence-logs")
        self.assertEqual(status, 200, data)
        names = {row["name"] for row in data["logs"]}
        self.assertIn("build.log", names)
        self.assertIn("legacy_attempt1_build_smoke.log", names)
        self.assertNotIn("evil.exe", names)
        self.assertEqual(data["max_bytes"], _EVIDENCE_LOG_MAX_BYTES)

        # Read JSON + redaction; legacy filename readable (backward compatible).
        status, data, _ = _http_request(
            rt, "GET", "/api/projects/proj-logs/evidence-logs/legacy_attempt1_build_smoke.log")
        self.assertEqual(status, 200, data)
        self.assertIn("legacy old log content", data["content"])
        status, data, _ = _http_request(
            rt, "GET", "/api/projects/proj-logs/evidence-logs/build.log")
        self.assertEqual(status, 200, data)
        self.assertNotIn("sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ", data["content"])
        self.assertIn("REDACTED", data["content"])
        # raw=1 returns text/plain with redaction.
        status, _, raw = _http_request(
            rt, "GET", "/api/projects/proj-logs/evidence-logs/build.log?raw=1")
        self.assertEqual(status, 200)
        raw_text = raw.decode("utf-8", errors="replace")
        self.assertIn("REDACTED", raw_text)
        self.assertNotIn("sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ", raw_text)
        self.assertNotIn("tok-1234567890", raw_text)

        # Path traversal, non-whitelist, oversized rejected.
        for bad in (
            "/api/projects/proj-logs/evidence-logs/../secret.log",
            "/api/projects/proj-logs/evidence-logs/..%2fsecret.log",
            "/api/projects/proj-logs/evidence-logs/..%5csecret.log",
            "/api/projects/proj-logs/evidence-logs/evil.exe",
            "/api/projects/proj-logs/evidence-logs/missing.log",
            "/api/projects/proj-logs/evidence-logs/%2e%2e%2fsecret.log",
        ):
            status, _, payload = _http_request(rt, "GET", bad)
            self.assertNotEqual(status, 200, (bad, payload))
            self.assertIn(status, (400, 403, 404), (bad, status))
        status, data, _ = _http_request(
            rt, "GET", "/api/projects/proj-logs/evidence-logs/huge.log")
        self.assertEqual(status, 413, data)
        # Symlink candidate rejected (simulated where Windows cannot create symlink).
        with patch.object(Path, "is_symlink", new=lambda self: self.name == "link.log"):
            status, data, _ = _http_request(
                rt, "GET", "/api/projects/proj-logs/evidence-logs/link.log")
        self.assertEqual(status, 400, data)

    def test_lightweight_projection_preserves_requirement_defects_and_cross_scope(self) -> None:
        rt, _ = _new_runtime(self)
        key = (PROJECT, SPEC)
        rt.apply_command(PROJECT, "dispatch", {
            "group_id": "TG-LS-A", "spec_version": SPEC, "command_id": "cmd-44c-a"})
        req_defects = [
            {"task_id": "SYS-001", "finding": {
                "ac_id": f"SYS-001-AC{i}", "defect_type": "REQUIREMENT_DEFECT",
                "evidence": f"requirements conflict {i} " + ("x" * 1500),
                "requirement_quote": f"原始需求引用 {i}",
                "fix_hint": "回流 L1 修改需求",
                "failing_symbol_or_path": "game/src/main.js",
            }}
            for i in range(1, 8)
        ]
        cross_scope = [
            {"task_id": "SYS-001", "ac_id": f"SYS-002-AC{i}",
             "failing_symbol_or_path": f"game/src/systems/sys-002/file{i}.js",
             "evidence": "upstream " + ("y" * 1200)}
            for i in range(1, 13)
        ]
        failure = {
            "code": "E8_REQUIREMENT_DEFECT",
            "detail": "需求缺陷挂起 " + ("z" * 3000),
            "evidence": {
                "requirement_defects": req_defects,
                "cross_scope_upstream_findings": cross_scope,
                "findings": [{"id": "F1"}, {"id": "F2"}, {"id": "F3"}],
                "giant_blob": "g" * 50000,
            },
        }
        with closing(rt.service._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO total_integration "
                "(project_id, spec_version, state, repo_path, head_commit, head_tree, "
                "rework_generation, state_revision, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (PROJECT, SPEC, "COLLECTING", str(rt.state_root / "repo"), "d" * 40, "e" * 40, 1, 5,
                 "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z"),
            )
            db.execute(
                "INSERT INTO total_packages "
                "(project_id, spec_version, group_id, package_sha256, candidate_id, merge_revision, "
                "status, integration_base, candidate_commit, candidate_tree, receipt, failure, payload, "
                "promotion_pending, attempt, submitted_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (PROJECT, SPEC, "TG-LS-A", "p1", "c1", 1, "SUSPENDED_REQ_DEFECT", "", "", "",
                 None, json.dumps(failure), "{}", 0, 1,
                 "2026-01-01T00:00:01Z", "2026-01-01T00:00:01Z"),
            )
        light = rt.get_live_status_snapshot(PROJECT)
        pkgs = [p for p in light["integration"]["packages"] if p["group_id"] == "TG-LS-A"]
        self.assertEqual(len(pkgs), 1)
        ev = pkgs[0]["failure"]["evidence"]
        self.assertEqual(len(ev["requirement_defects"]), 5)
        self.assertEqual(len(ev["cross_scope_upstream_findings"]), 10)
        self.assertEqual(ev["findings"], [None, None, None])
        self.assertIn("requirement_quote", json.dumps(ev["requirement_defects"], ensure_ascii=False))
        self.assertNotIn("giant_blob", ev)
        self.assertLessEqual(len(json.dumps(pkgs[0], ensure_ascii=False)), 40000)

        # Consumer (/live-status rejected_packages) receives requirement_defects.
        payload = _capture_live_status(rt, PROJECT)
        rejected = {p["group_id"]: p for p in payload["rejected_packages"]}
        self.assertIn("TG-LS-A", rejected)
        self.assertEqual(len(rejected["TG-LS-A"]["requirement_defects"]), 5)
        self.assertTrue(rejected["TG-LS-A"]["requirement_defects"][0]["requirement_quote"])

    def test_diagnostic_summary_uses_group_rejection_and_rejected_pkg_dedupe(self) -> None:
        rt, _ = _new_runtime(self)
        key = (PROJECT, SPEC)
        rt.apply_command(PROJECT, "dispatch", {
            "group_id": "TG-LS-A", "spec_version": SPEC, "command_id": "cmd-44c-diag"})
        rejection = {
            "status": "REJECTED",
            "failure": {
                "code": "E8_BUILD_OVERWROTE_CANDIDATE",
                "detail": "tools/build.mjs 覆写了候选提交文件",
                "evidence": {
                    "overwritten_files": [{
                        "path": "game/src/main.js",
                        "expected_sha256": "a" * 16, "actual_sha256": "b" * 16,
                    }],
                    "build_smoke": {"evidence": {"error": "build.mjs overwrote src/main.js"}},
                },
            },
        }
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            grp = plan["dispatched"]["TG-LS-A"]
            grp["last_total_rejection"] = rejection
            for item in grp["items"].values():
                item["state"] = "WAITING_DISPOSITION"
                item["blocking"] = {
                    "block_id": "BLK-44C", "kind": "convergence_gate",
                    "reason": "same_failure_fingerprint repeated",
                }
                item["versions"] = [{
                    "version": 2, "sha256": "c" * 64,
                    "checks": [{"check_id": "SYS.L1.v1", "result": "PASS"}],
                    "files": [{"path": "game/src/main.js", "sha256": "d" * 64, "text": "x"}],
                }]
            rt.service._save(db, key, plan)
        # service_state lightweight (914) + full (1045) both get group_rejection.
        light = rt.get_live_status_snapshot(PROJECT)
        full = rt.get_snapshot(PROJECT)
        for snap in (light, full):
            items = list(snap["groups"]["TG-LS-A"]["items"].values())
            self.assertEqual(len(items), 1)
            diag = items[0]["diagnostic_summary"]
            self.assertEqual(diag["category"], "build_overwrite", diag)
            joined = " ".join(str(x) for x in diag["failed_highlights"])
            self.assertTrue("main.js" in joined or "build.mjs" in joined, diag)

        # server.py:3994 wave waiting-disposition projection path (uncached snapshot).
        clean_snap = json.loads(json.dumps(full))
        for it in clean_snap["groups"]["TG-LS-A"]["items"].values():
            it.pop("diagnostic_summary", None)
        _, wave_items = rt._wave_waiting_disposition_view(clean_snap)
        self.assertEqual(wave_items[0]["diagnostic_summary"]["category"], "build_overwrite")

        # server.py:6911 /live-status fallback path + rejected_packages dedupe for waiting group.
        crafted = json.loads(json.dumps(clean_snap))
        crafted["integration"] = {
            "counts": {"rejected": 2},
            "packages": [
                {"group_id": "TG-LS-A", "status": "REJECTED",
                 "failure": {"code": "E8_BUILD_SMOKE_FAILED", "detail": "a", "evidence": {}}},
                {"group_id": "TG-LS-B", "status": "REJECTED",
                 "failure": {"code": "E8_L2_QA_FAILED", "detail": "b", "evidence": {"findings": []}}},
            ],
        }
        fake_rt = type("FakeRT", (), {
            "service": rt.service, "state_root": rt.state_root, "guard": rt.guard,
            "get_live_status_snapshot": lambda self, pid: crafted,
            "active_autoruns_for": lambda self, pid: [],
            "state_clock": lambda self: 1,
            "active_autorun_rev": lambda self: 0,
        })()
        payload = _capture_live_status(fake_rt, PROJECT)
        self.assertEqual(len(payload["waiting_dispositions"]), 1)
        self.assertEqual(
            payload["waiting_dispositions"][0]["diagnostic_summary"]["category"],
            "build_overwrite",
        )
        rej_groups = [p["group_id"] for p in payload["rejected_packages"]]
        self.assertNotIn("TG-LS-A", rej_groups)
        self.assertIn("TG-LS-B", rej_groups)

    def test_autorun_guidance_normalization(self) -> None:
        self.assertEqual(_normalize_autorun_guidance(None), "")
        self.assertEqual(_normalize_autorun_guidance("  修 replay  "), "修 replay")
        with self.assertRaises(OrchestratorError):
            _normalize_autorun_guidance("x" * 2001)
        with self.assertRaises(OrchestratorError):
            _normalize_autorun_guidance(123)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for the 2026-12-29 UI gaps & companion backend fixes."""

from __future__ import annotations

import hashlib
import io
import json
from http.client import HTTPResponse
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest

from execution_plane.server import ExecutionRequestHandler
from orchestrator.server import OrchestratorRequestHandler
from se_contracts.schemas import OrchestratorError

ROOT = Path(__file__).resolve().parents[1]


class _MemoryConnection:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.sent = bytearray()

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self._data)

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _http_get(handler_cls, server_obj, path: str):
    req_bytes = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("utf-8")
    conn = _MemoryConnection(req_bytes)
    handler_cls(conn, ("127.0.0.1", 10000), server_obj)
    resp = HTTPResponse(_MemoryConnection(bytes(conn.sent)))
    resp.begin()
    return resp.status, resp.headers, resp.read()


def _extract_js_function_block(src: str, signature_prefix: str) -> str:
    start = src.index(signature_prefix)
    brace_start = src.index("{", start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"Unclosed JS function starting at: {signature_prefix}")


class ExecutionLiveStatusWaitingDispositionsTest(unittest.TestCase):
    def test_live_status_includes_only_eligible_waiting_dispositions(self) -> None:
        snap = {
            "project_id": "proj-wd",
            "project_name": "WD Demo",
            "spec_version": "v1.0.0",
            "paused": False,
            "authorization_revoked": False,
            "last_event_seq": 12,
            "plan": {"groups": [{"group_id": "G1"}, {"group_id": "G2"}, {"group_id": "G3"}]},
            "integration": {"counts": {"merged": 1}, "packages": []},
            "groups": {
                "G1": {
                    "group_id": "G1",
                    "state_revision": 7,
                    "mutable": True,
                    "delivery": None,
                    "pending_review": None,
                    "manifest": {"authorization_id": "auth-1"},
                    "items": {
                        "SYS-001": {
                            "title": "主循环规则",
                            "discipline": "system",
                            "state": "WAITING_DISPOSITION",
                            "blocking": {
                                "block_id": "BLK-001",
                                "kind": "convergence_gate",
                                "reason": "连续返工未收敛，请人工裁决",
                            },
                        },
                        "ART-001": {
                            "title": "主角立绘",
                            "discipline": "art",
                            "state": "PENDING_GOD",
                            "rigidity": "RIGID",
                            "state_revision": 3,
                            "artifact": {"version": 1, "sha256": "abc123", "files": [], "checks": []},
                            "acceptance_criteria": [],
                        },
                    },
                },
                "G2": {
                    "group_id": "G2",
                    "state_revision": 4,
                    "mutable": False,
                    "delivery": {"status": "MERGED"},
                    "pending_review": None,
                    "items": {
                        "SYS-002": {
                            "title": "已交付组残留状态",
                            "discipline": "system",
                            "state": "WAITING_DISPOSITION",
                            "blocking": {"block_id": "BLK-002", "kind": "no_verdict", "reason": "should be skipped"},
                        },
                    },
                },
                "G3": {
                    "group_id": "G3",
                    "state_revision": 5,
                    "mutable": True,
                    "delivery": None,
                    "pending_review": {"reason": "组级暂停待审", "stage": "review"},
                    "items": {
                        "SYS-003": {
                            "title": "组级挂起任务",
                            "discipline": "system",
                            "state": "WAITING_DISPOSITION",
                            "blocking": {"block_id": "BLK-003", "kind": "convergence_gate", "reason": "should be skipped"},
                        },
                    },
                },
            },
        }
        fake_runtime = SimpleNamespace(
            get_live_status_snapshot=lambda pid: snap,
            active_autoruns_for=lambda pid: [],
            service=SimpleNamespace(total_merger=None, state_root=Path(tempfile.gettempdir())),
        )
        server_obj = SimpleNamespace(runtime=fake_runtime)

        status, _, raw = _http_get(ExecutionRequestHandler, server_obj, "/api/projects/proj-wd/live-status")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))

        wd_list = data.get("waiting_dispositions")
        self.assertIsInstance(wd_list, list)
        self.assertEqual(len(wd_list), 1)
        entry = wd_list[0]
        self.assertEqual(entry["group_id"], "G1")
        self.assertEqual(entry["task_id"], "SYS-001")
        self.assertEqual(entry["block_id"], "BLK-001")
        self.assertEqual(entry["kind"], "convergence_gate")
        self.assertIn("连续返工未收敛", entry["reason"])
        self.assertEqual(entry["group_state_revision"], 7)

        pr_ids = {(r["group_id"], r["task_id"]) for r in data.get("pending_reviews", [])}
        self.assertEqual(pr_ids, {("G1", "ART-001")})


class OrchestratorPendingScenariosEndpointTest(unittest.TestCase):
    def _make_server(self, workspaces: dict[str, Path]):
        def _get_session(project_id: str):
            if project_id not in workspaces:
                raise OrchestratorError("ERR_PROJECT_NOT_FOUND", f"未找到项目: {project_id}")
            return {"project_id": project_id}

        engine = SimpleNamespace(
            get_session=_get_session,
            workspace_mgr=SimpleNamespace(main_workspace=lambda pid: workspaces[pid]),
            cfg={},
        )
        return SimpleNamespace(engine=engine)

    def test_returns_scenario_contents_sha256_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            scen_dir = ws / "game" / "tests" / "scenarios"
            sub_dir = scen_dir / "nested"
            sub_dir.mkdir(parents=True)

            yaml_bytes = "id: s1\ntitle: 第一幕测试\n".encode("utf-8")
            yml_bytes = "id: s2\nsteps: []\n".encode("utf-8")
            json_bytes = '{"id":"s3","ok":true}\n'.encode("utf-8")
            huge_text = "x" * 32768 + "TAIL_AFTER_LIMIT"
            huge_bytes = huge_text.encode("utf-8")

            (scen_dir / "a.yaml").write_bytes(yaml_bytes)
            (sub_dir / "b.yml").write_bytes(yml_bytes)
            (scen_dir / "c.json").write_bytes(json_bytes)
            (scen_dir / "huge.yaml").write_bytes(huge_bytes)
            (scen_dir / "ignore.txt").write_text("not a scenario", encoding="utf-8")

            server_obj = self._make_server({"proj-s": ws})
            status, _, raw = _http_get(
                OrchestratorRequestHandler, server_obj, "/api/projects/proj-s/scenarios/pending"
            )
            self.assertEqual(status, 200)
            payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(payload["project_id"], "proj-s")

            by_path = {item["path"]: item for item in payload["files"]}
            self.assertEqual(
                list(by_path.keys()),
                [
                    "game/tests/scenarios/a.yaml",
                    "game/tests/scenarios/c.json",
                    "game/tests/scenarios/huge.yaml",
                    "game/tests/scenarios/nested/b.yml",
                ],
            )
            self.assertEqual(by_path["game/tests/scenarios/a.yaml"]["content"], yaml_bytes.decode("utf-8"))
            self.assertEqual(
                by_path["game/tests/scenarios/a.yaml"]["sha256"],
                hashlib.sha256(yaml_bytes).hexdigest(),
            )
            self.assertFalse(by_path["game/tests/scenarios/a.yaml"]["truncated"])

            self.assertEqual(
                by_path["game/tests/scenarios/nested/b.yml"]["sha256"],
                hashlib.sha256(yml_bytes).hexdigest(),
            )
            self.assertFalse(by_path["game/tests/scenarios/nested/b.yml"]["truncated"])

            self.assertEqual(
                by_path["game/tests/scenarios/c.json"]["sha256"],
                hashlib.sha256(json_bytes).hexdigest(),
            )
            self.assertFalse(by_path["game/tests/scenarios/c.json"]["truncated"])

            huge_entry = by_path["game/tests/scenarios/huge.yaml"]
            self.assertTrue(huge_entry["truncated"])
            self.assertEqual(len(huge_entry["content"]), 32768)
            self.assertNotIn("TAIL_AFTER_LIMIT", huge_entry["content"])
            self.assertEqual(huge_entry["sha256"], hashlib.sha256(huge_bytes).hexdigest())

    def test_missing_scenarios_dir_returns_empty_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            server_obj = self._make_server({"proj-empty": Path(td)})
            status, _, raw = _http_get(
                OrchestratorRequestHandler, server_obj, "/api/projects/proj-empty/scenarios/pending"
            )
            self.assertEqual(status, 200)
            payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(payload, {"project_id": "proj-empty", "files": []})

    def test_unknown_project_returns_404(self) -> None:
        server_obj = self._make_server({})
        status, _, raw = _http_get(
            OrchestratorRequestHandler, server_obj, "/api/projects/no-such-project/scenarios/pending"
        )
        self.assertEqual(status, 404)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload.get("error_code"), "ERR_PROJECT_NOT_FOUND")


class ExecutionJsContractsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.src = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")

    def test_advanced_panel_mounted_in_both_board_branches(self) -> None:
        self.assertIn("const advancedPanelHtml =", self.src)
        matches = re.findall(r"board\.innerHTML\s*=\s*`[^`]*\$\{advancedPanelHtml\}[^`]*`;", self.src)
        self.assertEqual(len(matches), 2, f"Expected advancedPanelHtml in both board.innerHTML branches, got {len(matches)}")

    def test_group_pills_and_total_integration_pinning(self) -> None:
        self.assertIn('aria-label="切换执行组"', self.src)
        self.assertIn('data-exec-action="select"', self.src)
        self.assertIn("const shouldPinTotalIntegration = Boolean(", self.src)
        self.assertGreaterEqual(self.src.count("shouldPinTotalIntegration ? totalIntegrationHtml"), 2)

    def test_playwindow_guard_removed_and_endpoint_used(self) -> None:
        self.assertNotIn('if (false && status && globalThis.location?.pathname.startsWith("/execution/"))', self.src)
        self.assertIn('if (status && globalThis.location?.pathname.startsWith("/execution/"))', self.src)
        self.assertIn('const prefix = API_BASE || "/execution";', self.src)
        self.assertIn("${prefix}/api/playwindow/packages?project_id=", self.src)


class OrchestratorFrontendContractsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        cls.index_html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")

    def test_required_global_handlers_exist(self) -> None:
        for symbol in (
            "window.openCrModal",
            "window.pauseL2FromBar",
            "window.cancelRunningL2FromBar",
            "window.openG4GatePanel",
            "window.togglePendingScenarioPreview",
        ):
            self.assertIn(symbol, self.app_js)

    def test_act_l3_criteria_change_supports_review_reject(self) -> None:
        block = _extract_js_function_block(self.app_js, "window.actL3CriteriaChange = async")
        self.assertIn('decisionOverride = ""', block)
        self.assertIn('if (op === "review")', block)
        self.assertIn('decisionOverride === "REJECT" ? "REJECT" : "APPROVE"', block)
        self.assertIn("actL3CriteriaChange('${esc(rid)}','review','REJECT')", self.app_js)

    def test_no_silent_human_sig_forgery_or_quick_g4_click(self) -> None:
        self.assertNotIn("human-sig:", self.app_js)
        self.assertNotIn("btn-quick-g4')?.click", self.app_js)

    def test_execution_tools_and_checks_not_force_hidden(self) -> None:
        tools_match = re.search(r'<div[^>]*id="execution-tools"[^>]*>', self.index_html)
        checks_match = re.search(r'<details[^>]*id="execution-checks"[^>]*>', self.index_html)
        self.assertIsNotNone(tools_match)
        self.assertIsNotNone(checks_match)
        for tag in (tools_match.group(0), checks_match.group(0)):
            self.assertNotIn("display:none!important", tag.replace(" ", "").lower())
            self.assertNotIn('aria-hidden="true"', tag)


class StudioFrontendContractsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.src = (ROOT / "studio_frontend" / "app.js").read_text(encoding="utf-8")

    def test_attention_and_live_strip_handle_waiting_dispositions(self) -> None:
        bundle_fn = _extract_js_function_block(self.src, "function buildAttentionBundle()")
        modal_fn = _extract_js_function_block(self.src, "function renderAttentionModal(")
        strip_fn = _extract_js_function_block(self.src, "function renderStudioLiveStrip()")

        self.assertIn("waiting_dispositions", bundle_fn)
        self.assertIn('"waiting_disposition"', bundle_fn)
        self.assertIn('"waiting_disposition"', modal_fn)
        self.assertIn('"waiting_disposition"', strip_fn)

    def test_live_strip_has_pause_and_cancel_controls(self) -> None:
        strip_fn = _extract_js_function_block(self.src, "function renderStudioLiveStrip()")
        self.assertIn('data-studio-live-act="l2-pause"', strip_fn)
        self.assertIn('data-studio-live-act="l2-cancel-running"', strip_fn)
        self.assertIn("/control/pause", self.src)
        self.assertIn("/control/cancel_running", self.src)


if __name__ == "__main__":
    unittest.main()

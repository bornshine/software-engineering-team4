"""Single-source-of-truth frontend/backend contract alignment & round-trip tests (Batch D)."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import unittest
from pathlib import Path

from orchestrator._descoping_simulation import _validate_report
from se_contracts.acceptance_contract import validate_change_request
from se_contracts.hashing import stable_json_sha256

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "se_contracts" / "ui_action_contract.json"


def _run_node(script: str) -> str:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return proc.stdout.strip()


class UiActionContractSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

    def test_contract_has_all_required_sections_and_key_guards(self) -> None:
        self.assertEqual(self.contract.get("schema_version"), "ui-action-contract/v1")
        for section in (
            "total_package_status",
            "total_integration_state",
            "l3_item_state",
            "ccr_status_rules",
            "l2_waiting_decision_rules",
            "l2_project_state",
            "payload_contracts",
        ):
            self.assertIn(section, self.contract)

        req_defect = self.contract["total_package_status"]["SUSPENDED_REQ_DEFECT"]
        self.assertIn("autorun_rework", req_defect["forbidden_actions"])
        self.assertIn("open_cr_v2", req_defect["allowed_actions"])
        self.assertIn("goto_l2_cr", req_defect["allowed_actions"])

        pending_g2 = self.contract["ccr_status_rules"]["APPROVED_PENDING_SCENARIO_G2"]
        self.assertIn("reject", pending_g2["forbidden_actions"])

        l1_change = self.contract["ccr_status_rules"]["AWAITING_DECISION"]["when_change_type_L1_CHANGE"]
        self.assertIn("adjudicate_approve", l1_change["forbidden_actions"])

        # Item 27 contract entries: COLLECTING reject_total, async run_qa_final 202, qa_final findings, overwrite error code
        collecting_cond = self.contract["total_integration_state"]["COLLECTING"]["conditional_actions"]
        self.assertIn("reject_total", collecting_cond)
        run_qa_contract = self.contract["payload_contracts"]["run_qa_final"]
        self.assertEqual(run_qa_contract["async_response_status"], 202)
        self.assertIn("async", run_qa_contract["optional_fields"])
        self.assertIn("stage_label", run_qa_contract["job_poll_fields"])
        qa_fields = self.contract["payload_contracts"]["live_status_response"]["qa_final_fields"]
        for req_field in ("reviewer_model", "l2_decision", "l2_summary", "l2_notes", "l2_findings", "suggested_reject_groups"):
            self.assertIn(req_field, qa_fields)
        self.assertEqual(
            self.contract["payload_contracts"]["live_status_response"]["qa_final_stage_event"]["event_type"],
            "qa_final_stage",
        )
        self.assertIn(
            "E8_BUILD_OVERWROTE_CANDIDATE",
            self.contract["payload_contracts"]["known_integration_error_codes"],
        )


class StaticRouteAndDualModeAlignmentTest(unittest.TestCase):
    def test_frontend_api_routes_exist_on_backend_servers(self) -> None:
        delib_srv = (ROOT / "deliberation" / "server.py").read_text(encoding="utf-8")
        orch_srv = (ROOT / "orchestrator" / "server.py").read_text(encoding="utf-8")
        exec_srv = (ROOT / "execution_plane" / "server.py").read_text(encoding="utf-8")
        studio_srv = (ROOT / "studio" / "server.py").read_text(encoding="utf-8")

        # Key endpoints verified across all 4 servers
        for route_token in (
            "/api/settings/model-pool/refresh",
            "/api/settings/model-pool/apply",
            "/api/projects",
            "/delta-rfc",
            "/human-notes",
        ):
            self.assertIn(route_token, delib_srv)

        for route_token in (
            "/api/projects/([^/]+)/descoping",
            "/api/projects/([^/]+)/checks/build-smoke",
            "/api/projects/([^/]+)/change-requests/v2",
            "/api/projects/([^/]+)/execution/criteria-change-requests",
            "/api/projects/([^/]+)/scenarios/pending",
        ):
            self.assertIn(route_token, orch_srv)

        for route_token in (
            "/api/projects/([^/]+)/live-status",
            "/api/projects/([^/]+)/items/([^/]+)/model-options",
            "/api/projects/([^/]+)/items/([^/]+)/diagnostic",
            "/api/projects/([^/]+)/execution/autorun_wave",
            "/api/projects/([^/]+)/execution/([a-z_]+)",
        ):
            self.assertIn(route_token, exec_srv)

        for route_token in (
            "/api/studio/handoff-to-orchestrator",
            "/api/studio/cr-to-deliberation",
            "/api/studio/model-pool/failover",
            "/api/studio/engine-plugins/scaffold",
        ):
            self.assertIn(route_token, studio_srv)

    def test_dual_mode_no_standalone_dead_buttons_or_unguarded_cross_layer_fetch(self) -> None:
        exec_js = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

        # Standalone L3 must guard /orchestrator/ sync behind IN_STUDIO
        sync_idx = exec_js.index("/orchestrator/api/projects/")
        preceding = exec_js[max(0, sync_idx - 260) : sync_idx]
        self.assertIn("IN_STUDIO", preceding, "execution.js /orchestrator sync fetch must be guarded by IN_STUDIO")

        # Standalone L3 goto_l2_scenario must not blindly assign window.location.href = `/orchestrator/...`
        self.assertNotIn("window.location.href = `/orchestrator/", exec_js)

        # Placeholder must use real registered plugin ID godot4-2d, not invalid godot-4-2d
        self.assertNotIn("godot-4-2d", exec_js)
        self.assertIn("godot4-2d", exec_js)

        # Legacy invalid CCR change_types must be completely removed
        self.assertNotIn("THRESHOLD_TUNING", exec_js)
        self.assertNotIn("SCENARIO_CLARIFY", exec_js)

        # L2 top-level /orchestrator/ must also trigger autorun_wave alongside IN_STUDIO
        self.assertIn('(IN_STUDIO || API_BASE === "/orchestrator") && currentProjectId', app_js)

        # L2 !IN_STUDIO branch must not have a dead button that only runs if(window.parent!==window)
        self.assertNotIn("去执行层看试玩窗与待审 →</button>", app_js.replace("window.open", "REPLACED_OK").split("window.parent.postMessage({type:'studio:switch-layer',layer:'execution'")[0] if False else "")
        dead_btn_re = re.compile(
            r'onclick="if\(window\.parent!==window\)\{[^}]*\}"[^>]*>去执行层看试玩窗与待审 →'
        )
        self.assertIsNone(dead_btn_re.search(app_js), "Found dead !IN_STUDIO button in frontend/app.js")


class RoundTripContractAlignmentTest(unittest.TestCase):
    def test_l3_ccr_payload_accepted_by_real_backend_validate_change_request(self) -> None:
        file_sha = hashlib.sha256(b"export const ok = true;\n").hexdigest()
        basis_sha = hashlib.sha256(b"basis-v3").hexdigest()
        acceptance_contract = {
            "version": 1,
            "tasks": {
                "SYS-001": [
                    {
                        "ac_id": "SYS-001-AC1",
                        "source_req_id": "SYS-001",
                        "source_ac_id": "AC-1",
                        "observable_statement": "点击按钮后灯在 100ms 内切换状态",
                        "strength": "TARGET",
                        "range": ["50", "200"],
                        "check_type": "qa_rubric",
                    }
                ]
            },
        }
        contract_sha = stable_json_sha256(acceptance_contract)
        published_plan = {
            "plan_sha256": hashlib.sha256(b"plan-v3").hexdigest(),
            "acceptance": {
                "acceptance_basis_sha256": basis_sha,
                "acceptance_basis": {
                    "acceptance_contract_sha256": contract_sha,
                    "acceptance_contract": acceptance_contract,
                },
            },
        }
        snapshot = {"plan": {"published_plan": published_plan}}
        group = {
            "group_id": "TG-M01",
            "state_revision": 4,
            "acceptance_binding": {
                "acceptance_basis_sha256": basis_sha,
                "acceptance_contract_sha256": contract_sha,
            },
        }
        item = {
            "task_id": "SYS-001",
            "req_id": "SYS-001",
            "artifact": {
                "version": 2,
                "files": [{"path": "game/src/main.js", "sha256": file_sha}],
                "checks": [{"check_id": "SYS.L1.v1", "result": "FAIL"}],
            },
            "versions": [
                {"version": 1, "files": [], "checks": []},
                {
                    "version": 2,
                    "files": [{"path": "game/src/main.js", "sha256": file_sha}],
                    "checks": [{"check_id": "SYS.L1.v1", "result": "FAIL"}],
                },
            ],
        }
        script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("frontend/execution.js", "utf8");
const makeEl = () => ({{ addEventListener: () => {{}}, querySelector: () => null, querySelectorAll: () => [], classList: {{ add: () => {{}}, remove: () => {{}}, toggle: () => {{}} }}, style: {{}}, dataset: {{}} }});
const ctx = {{
  console, setTimeout, clearTimeout, setInterval, clearInterval, Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, RegExp, Error, Promise,
  crypto: require("crypto").webcrypto,
  esc: (s) => String(s ?? ""),
  document: {{ getElementById: (id) => (id === "execution-board" || id === "execution-status" ? makeEl() : null), addEventListener: () => {{}}, hidden: false }},
  window: {{ addEventListener: () => {{}}, location: {{ pathname: "/execution/", search: "", hash: "", origin: "http://127.0.0.1" }} }},
  IN_STUDIO: false,
  EXECUTION_ENTRY: true,
  API_BASE: "/execution",
  withApiBase: (u) => u,
}};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);
const req = ctx.__executionUiTruth__.buildCcrRequestPayload(
  {json.dumps(snapshot, ensure_ascii=False)},
  {json.dumps(group, ensure_ascii=False)},
  {json.dumps(item, ensure_ascii=False)},
  {{
    change_type: "IN_ENVELOPE_TARGET",
    ac_id: "SYS-001-AC1",
    proposed_standard: "点击按钮后灯在 150ms 内切换状态",
    reproduction: "实测低配设备响应为 120ms，稳定落在 [50, 200] 包络内",
  }}
);
console.log(JSON.stringify(req));
"""
        ccr_request = json.loads(_run_node(script))
        # Real backend validator must accept with zero error!
        matched_item = validate_change_request(ccr_request, published_plan, "SYS-001")
        self.assertEqual(matched_item["ac_id"], "SYS-001-AC1")

    def test_l2_descoping_payload_accepted_by_real_backend_validator(self) -> None:
        script = """
global.window = { location: { pathname: "/", search: "", hash: "", origin: "http://127.0.0.1" }, addEventListener: () => {}, parent: null };
global.window.parent = global.window;
const l2 = require("./frontend/app.js");
const payload = l2.buildDescopingPayload({ available_hours: 12, estimated_remaining_hours: 20, note: "压缩非核心" });
console.log(JSON.stringify(payload));
"""
        payload = json.loads(_run_node(script))
        avail, est, _, errors = _validate_report(payload)
        self.assertEqual(errors, [])
        self.assertEqual(avail, 12.0)
        self.assertEqual(est, 20.0)

    def test_l2_ccr_permissions_build_smoke_and_g2_rewrite_rules(self) -> None:
        script = """
global.window = { location: { pathname: "/", search: "", hash: "", origin: "http://127.0.0.1" }, addEventListener: () => {}, parent: null };
global.window.parent = global.window;
const l2 = require("./frontend/app.js");
const out = {
  pendingG2: l2.getCcrUiPermissions({ status: "APPROVED_PENDING_SCENARIO_G2", request: { change_type: "CLARIFY" } }),
  l1Change: l2.getCcrUiPermissions({ status: "AWAITING_DECISION", envelope_check: "policy_disabled", request: { change_type: "L1_CHANGE" } }),
  policyDisabledEq: l2.getCcrUiPermissions({ status: "AWAITING_DECISION", envelope_check: "policy_disabled", request: { change_type: "EQUIVALENT_MEASUREMENT" } }),
  indepReviewEq: l2.getCcrUiPermissions({ status: "AWAITING_DECISION", envelope_check: "requires_independent_review", request: { change_type: "EQUIVALENT_MEASUREMENT" } }),
  approved: l2.getCcrUiPermissions({ status: "APPROVED", request: { change_type: "CLARIFY" } }),
  smokeFail: l2.formatBuildSmokeResult({ ok: false, record: { result: "FAIL", detail: "syntax error" } }),
  smokePass: l2.formatBuildSmokeResult({ ok: true, record: { result: "PASS" } }),
  rewriteExecDispatched: l2.canRewriteScenarioInG2("execution", { G1: {} }),
  rewriteExecEmpty: l2.canRewriteScenarioInG2("execution", {}),
  rewriteOrchDispatched: l2.canRewriteScenarioInG2("orchestrator", { G1: {} }),
};
console.log(JSON.stringify(out));
"""
        res = json.loads(_run_node(script))
        # APPROVED_PENDING_SCENARIO_G2: reject MUST be false
        self.assertFalse(res["pendingG2"]["canReject"])
        self.assertFalse(res["pendingG2"]["canAdjudicateApprove"])
        # L1_CHANGE: adjudicate approve MUST be false, openDeltaRfc MUST be true
        self.assertFalse(res["l1Change"]["canAdjudicateApprove"])
        self.assertTrue(res["l1Change"]["canOpenDeltaRfc"])
        self.assertTrue(res["l1Change"]["canReject"])
        # policy_disabled: independent review MUST be false even for EQUIVALENT_MEASUREMENT
        self.assertFalse(res["policyDisabledEq"]["canReview"])
        # requires_independent_review: independent review MUST be true
        self.assertTrue(res["indepReviewEq"]["canReview"])
        # APPROVED: withdraw true, reject false
        self.assertTrue(res["approved"]["canWithdraw"])
        self.assertFalse(res["approved"]["canReject"])
        # Build smoke failure MUST report error, never OK
        self.assertFalse(res["smokeFail"]["ok"])
        self.assertEqual(res["smokeFail"]["level"], "error")
        self.assertEqual(res["smokeFail"]["result"], "FAIL")
        self.assertNotIn("OK", res["smokeFail"]["message"])
        self.assertTrue(res["smokePass"]["ok"])
        self.assertEqual(res["smokePass"]["level"], "ok")
        # G2 rewrite_scenario forbidden in execution owner with dispatched groups
        self.assertFalse(res["rewriteExecDispatched"])
        self.assertTrue(res["rewriteExecEmpty"])
        self.assertTrue(res["rewriteOrchDispatched"])

    def test_suspended_req_defect_never_renders_autorun_rework_in_execution_or_studio(self) -> None:
        # 1) frontend/execution.js renderTotalIntegration + getRunQaFinalBlockers
        exec_script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("frontend/execution.js", "utf8");
const makeEl = () => ({ addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [], classList: { add: () => {}, remove: () => {}, toggle: () => {} }, style: {}, dataset: {} });
const ctx = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, RegExp, Error, Promise,
  esc: (s) => String(s ?? ""),
  document: { getElementById: (id) => (id === "execution-board" || id === "execution-status" ? makeEl() : null), addEventListener: () => {}, hidden: false },
  window: { addEventListener: () => {}, location: { pathname: "/execution/", search: "", hash: "", origin: "http://127.0.0.1" } },
  IN_STUDIO: true,
  EXECUTION_ENTRY: true,
  API_BASE: "/execution",
  withApiBase: (u) => u,
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);
const htmlReq = ctx.__executionUiTruth__.renderTotalIntegration({
  remote_role: "execution",
  groups: { "G-REQ": { group_id: "G-REQ", items: {} } },
  integration: {
    state: "COLLECTING",
    expected_groups: ["G-REQ"],
    expected_total: 1,
    expected_merged: 0,
    counts: { suspended_req_defect: 1 },
    packages: [{
      group_id: "G-REQ",
      status: "SUSPENDED_REQ_DEFECT",
      failure: { code: "ERR_REQUIREMENT_DEFECT", detail: "需求冲突：亮灯当帧点击语义矛盾" },
      requirement_defects: [{ ac_id: "SYS-001-AC2", evidence: "点击亮灯当帧要求既无效又得分", fix_hint: "明确当帧判定规则" }],
    }],
  },
});
const htmlCodeRej = ctx.__executionUiTruth__.renderTotalIntegration({
  remote_role: "execution",
  groups: { "G-CODE": { group_id: "G-CODE", items: {} } },
  integration: {
    state: "COLLECTING",
    expected_groups: ["G-CODE"],
    expected_total: 1,
    expected_merged: 0,
    counts: { rejected: 1 },
    packages: [{
      group_id: "G-CODE",
      status: "REJECTED",
      failure: { code: "E8_BUILD_SMOKE_FAILED", detail: "语法错误" },
    }],
  },
});
const blockersDirty = ctx.__executionUiTruth__.getRunQaFinalBlockers({
  state: "COLLECTING",
  expected_total: 2,
  expected_merged: 1,
  packages: [{ group_id: "G-1", status: "DIRTY" }],
  seam_receipts: [{ checkpoint_id: "XINTEG-STATIC-01", status: "FAILED" }],
});
const blockersClean = ctx.__executionUiTruth__.getRunQaFinalBlockers({
  state: "COLLECTING",
  completion: { declared_by: "human_director" },
  expected_total: 2,
  expected_merged: 2,
  packages: [{ group_id: "G-1", status: "MERGED" }],
  seam_receipts: [{ checkpoint_id: "XINTEG-STATIC-01", status: "PASS" }],
});
console.log(JSON.stringify({ htmlReq, htmlCodeRej, blockersDirty, blockersClean }));
"""
        exec_out = json.loads(_run_node(exec_script))
        self.assertIn('data-exec-action="goto_l2_cr"', exec_out["htmlReq"])
        self.assertIn("SYS-001-AC2", exec_out["htmlReq"])
        self.assertNotIn('data-exec-action="autorun_rework"', exec_out["htmlReq"])
        self.assertIn('data-exec-action="autorun_rework"', exec_out["htmlCodeRej"])
        self.assertGreaterEqual(len(exec_out["blockersDirty"]), 3)
        self.assertEqual(exec_out["blockersClean"], [])

        # 2) studio_frontend/app.js attention bundle + modal for SUSPENDED_REQ_DEFECT, budget, qa_failed, total_acceptance
        studio_script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("studio_frontend/app.js", "utf8");
const fakeNodes = new Map();
function makeNode(id) {
  const cls = new Set();
  return {
    id,
    innerHTML: "",
    textContent: "",
    className: "",
    dataset: {},
    style: {},
    classList: {
      add: (...a) => a.forEach((x) => cls.add(x)),
      remove: (...a) => a.forEach((x) => cls.delete(x)),
      toggle: (k, f) => (f === undefined ? (cls.has(k) ? cls.delete(k) : cls.add(k)) : (f ? cls.add(k) : cls.delete(k))),
      contains: (k) => cls.has(k),
    },
    addEventListener: () => {},
    querySelector: () => null,
    querySelectorAll: () => [],
    setAttribute: () => {},
    getAttribute: () => "",
  };
}
const getEl = (id) => {
  if (!fakeNodes.has(id)) fakeNodes.set(id, makeNode(id));
  return fakeNodes.get(id);
};
const ctx = {
  console, Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, RegExp, Error, Promise, URLSearchParams, encodeURIComponent,
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  clearInterval: () => {},
  fetch: () => Promise.resolve({ ok: true, status: 200, json: async () => ({ links: [], modes: {}, models_summary: {} }) }),
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  document: {
    getElementById: getEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {},
    hidden: false,
    activeElement: null,
  },
  window: {
    addEventListener: () => {},
    location: { hash: "", search: "", pathname: "/", origin: "http://127.0.0.1" },
    history: { replaceState: () => {} },
  },
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);
const ui = ctx.__studioUiTruth__;
ui.setActiveProject("proj-d", { broadcast: false, persist: false });
ui.setLiveStatusForTest({
  project_id: "proj-d",
  total_groups: 2,
  merged_groups: 1,
  executing: [],
  pending_reviews: [],
  waiting_dispositions: [],
  pending_group_reviews: [],
  ai_errors: [],
  capacity: { budget: { blocked: true, reason: "费用已达上限 $5.00", cost_used: 5.0, cost_cap: 5.0, calls_used: 40, calls_cap: 100 } },
  integration: {
    state: "COLLECTING",
    qa_final: { passed: false, blocking_reasons: ["l1_checks_failed"], release_blockers: ["mock_mode_not_release_eligible"], l2_error: "QA 超时", release_gate_error: "入口黑屏" },
  },
  rejected_packages: [{
    group_id: "G-REQ",
    title: "开关灯主循环",
    status: "SUSPENDED_REQ_DEFECT",
    code: "ERR_REQUIREMENT_DEFECT",
    raw_detail: "需求矛盾",
    requirement_defects: [{ ac_id: "SYS-001-AC1", evidence: "亮灯与得分条件互斥", fix_hint: "调整评分窗口" }],
  }],
});
const bundle = ui.buildAttentionBundle();
ui.handleStudioLiveAction("open-modal", "", "");
const modalHtml = getEl("studio-attention-modal").innerHTML;
console.log(JSON.stringify({ kinds: bundle.items.map((x) => x.kind), modalHtml }));
"""
        st_out = json.loads(_run_node(studio_script))
        self.assertIn("budget_blocked", st_out["kinds"])
        self.assertIn("qa_failed", st_out["kinds"])
        self.assertIn("rejected_pkg", st_out["kinds"])
        self.assertIn('data-attn-act="open-req-defect-cr"', st_out["modalHtml"])
        self.assertIn("SYS-001-AC1", st_out["modalHtml"])
        self.assertNotIn('data-attn-act="rework-group"', st_out["modalHtml"])
        self.assertNotIn("让 AI 自动返工重修", st_out["modalHtml"])
        self.assertIn("费用已达上限", st_out["modalHtml"])
        self.assertIn("QA 超时", st_out["modalHtml"])
        self.assertIn("入口黑屏", st_out["modalHtml"])

    def test_w4_4_qa_l2_error_wave_waiting_disposition_failover_warn_and_l1_only_poll_guard(self) -> None:
        # 1) execution.js: qa.l2_error (dict & string) + summarizeAutorunWaveResult
        exec_script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("frontend/execution.js", "utf8");
const makeEl = () => ({ addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [], classList: { add: () => {}, remove: () => {}, toggle: () => {} }, style: {}, dataset: {} });
const ctx = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, RegExp, Error, Promise,
  esc: (s) => String(s ?? ""),
  document: { getElementById: (id) => (id === "execution-board" || id === "execution-status" ? makeEl() : null), addEventListener: () => {}, hidden: false },
  window: { addEventListener: () => {}, location: { pathname: "/execution/", search: "", hash: "", origin: "http://127.0.0.1" } },
  IN_STUDIO: true,
  EXECUTION_ENTRY: true,
  API_BASE: "/execution",
  withApiBase: (u) => u,
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);
const api = ctx.__executionUiTruth__;
const htmlDict = api.renderTotalIntegration({
  remote_role: "execution",
  groups: {},
  integration: {
    state: "COLLECTING",
    qa_final: { passed: false, verdict: "NO_VERDICT", verification_mode: "real", l2_error: { error_code: "ERR_QA_TIMEOUT", message: "独立 QA 评审超时" } },
  },
});
const htmlStr = api.renderTotalIntegration({
  remote_role: "execution",
  groups: {},
  integration: {
    state: "COLLECTING",
    qa_final: { passed: false, verdict: "REJECT", verification_mode: "real", l2_error: "QA 评审服务异常" },
  },
});
const waveWithWd = api.summarizeAutorunWaveResult({
  delivered_groups: [],
  pending_review_groups: [],
  failed_groups: [],
  steps: [],
  stopped_reason: "no_runnable_groups",
  waiting_disposition_groups: ["TG-M01"],
  waiting_disposition_items: [{ group_id: "TG-M01", task_id: "SYS-001" }],
});
const waveNoWd = api.summarizeAutorunWaveResult({
  delivered_groups: [],
  pending_review_groups: [],
  failed_groups: [],
  steps: [],
  stopped_reason: "no_runnable_groups",
  waiting_disposition_groups: [],
  waiting_disposition_items: [],
});
console.log(JSON.stringify({ htmlDict, htmlStr, waveWithWd, waveNoWd }));
"""
        e_out = json.loads(_run_node(exec_script))
        self.assertIn("QA 评审报错：", e_out["htmlDict"])
        self.assertIn("独立 QA 评审超时", e_out["htmlDict"])
        self.assertIn("QA 评审报错：", e_out["htmlStr"])
        self.assertIn("QA 评审服务异常", e_out["htmlStr"])
        self.assertTrue(e_out["waveWithWd"]["focusDisposition"])
        self.assertEqual(e_out["waveWithWd"]["error"], "")
        self.assertIn("等待人工裁决", e_out["waveWithWd"]["notice"])
        self.assertNotIn("no_runnable_groups", e_out["waveWithWd"]["notice"])
        self.assertFalse(e_out["waveNoWd"]["focusDisposition"])
        self.assertEqual(e_out["waveNoWd"]["error"], "no_runnable_groups")

        # 2) studio_frontend/app.js: waiting_disposition classify + failover accepted:false + L1-only poll skip
        studio_script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("studio_frontend/app.js", "utf8");
const fakeNodes = new Map();
function makeNode(id) {
  const cls = new Set();
  return {
    id, innerHTML: "", textContent: "", className: "", dataset: {}, style: {},
    classList: {
      add: (...a) => a.forEach((x) => cls.add(x)),
      remove: (...a) => a.forEach((x) => cls.delete(x)),
      toggle: (k, f) => (f === undefined ? (cls.has(k) ? cls.delete(k) : cls.add(k)) : (f ? cls.add(k) : cls.delete(k))),
      contains: (k) => cls.has(k),
    },
    addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [],
    setAttribute: () => {}, getAttribute: () => "", appendChild: () => {}, remove: () => {},
  };
}
const getEl = (id) => { if (!fakeNodes.has(id)) fakeNodes.set(id, makeNode(id)); return fakeNodes.get(id); };
const fetched = [];
const ctx = {
  console, Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, RegExp, Error, Promise, URLSearchParams, encodeURIComponent,
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  fetch: (u) => {
    const url = String(u);
    fetched.push(url);
    if (url.includes("/api/studio/model-pool/failover")) {
      return Promise.resolve({
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          failover: { switched: true, failed_model: "old-m", new_model: "healthy-m" },
          autorun: { accepted: false, status: "rejected", error: "组已锁定" },
        }),
      });
    }
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ links: [], modes: {}, models_summary: {} }) });
  },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  document: {
    getElementById: getEl, querySelector: () => null, querySelectorAll: () => [],
    createElement: (t) => makeNode(t), addEventListener: () => {}, hidden: false, activeElement: null,
  },
  window: {
    addEventListener: () => {}, location: { hash: "", search: "", pathname: "/", origin: "http://127.0.0.1" },
    history: { replaceState: () => {} },
  },
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);
const ui = ctx.__studioUiTruth__;
(async () => {
  const wdOutcome = ui.classifyStudioJobOutcome({
    status: "succeeded",
    result: { stop_category: "noop", stopped_reason: "no_runnable_groups", paused_for_human: false, waiting_disposition_groups: ["TG-M02"], waiting_disposition_items: [{ group_id: "TG-M02", task_id: "SYS-002" }] },
  }, "并行波次推进");
  const noopOutcome = ui.classifyStudioJobOutcome({
    status: "succeeded",
    result: { stop_category: "noop", stopped_reason: "no_runnable_groups", paused_for_human: false, waiting_disposition_groups: [], waiting_disposition_items: [] },
  }, "并行波次推进");

  ui.setStudioStatusForTest({
    links: [{ project_id: "proj-new-l1", in_l1: true, in_l2: false, in_l3: false, l3_present: false, l1_stage: "STEP1_CARD_PICK", l2_state: null, l3_state: null }],
  });
  fetched.length = 0;
  ui.setActiveProject("proj-new-l1", { broadcast: false, persist: false });
  await ui.fetchProjectEvidence("proj-new-l1", { force: true });
  await ui.pollActiveProjectLive();
  const l1OnlyBlindFetches = fetched.filter((u) => u.includes("/orchestrator/api/projects/proj-new-l1") || u.includes("/execution/api/projects/proj-new-l1"));

  ui.setStudioStatusForTest({
    links: [{ project_id: "proj-new-l1", in_l1: true, in_l2: true, in_l3: true, l3_present: true, l1_stage: "FROZEN", l2_state: "RUNNING", l3_state: "COLLECTING" }],
  });
  const pollAfterHandoff = { l2: ui.shouldPollL2ForProject("proj-new-l1"), l3: ui.shouldPollL3ForProject("proj-new-l1") };

  ui.dismissAllToasts();
  await ui.handleStudioLiveAction("failover-model", "TG-M01", "SYS-001", { model: "old-m", disc: "system", err: "503" });
  const toasts = ui.getToastSnapshot();

  console.log(JSON.stringify({ wdOutcome, noopOutcome, l1OnlyBlindFetches, pollAfterHandoff, toasts }));
})();
"""
        s_out = json.loads(_run_node(studio_script))
        self.assertTrue(s_out["wdOutcome"]["pausedForHuman"])
        self.assertIn("等待人工裁决", s_out["wdOutcome"]["message"])
        self.assertNotIn("no_runnable_groups", s_out["wdOutcome"]["message"])
        self.assertFalse(s_out["noopOutcome"]["pausedForHuman"])
        self.assertEqual(s_out["l1OnlyBlindFetches"], [])
        self.assertEqual(s_out["pollAfterHandoff"], {"l2": True, "l3": True})
        self.assertTrue(
            any(t["kind"] == "warn" and "healthy-m" in t["msg"] and "组已锁定" in t["msg"] for t in s_out["toasts"]),
            f"Expected warn toast for rejected failover autorun: {s_out['toasts']}",
        )
        self.assertFalse(
            any(t["kind"] == "ok" and "healthy-m" in t["msg"] for t in s_out["toasts"]),
            f"Must not show green ok toast when failover autorun.accepted=false: {s_out['toasts']}",
        )

    def test_err_exec_conflict_preserves_real_blockers_and_total_panel_translates_blockers(self) -> None:
        l2_script = """
global.window = { location: { pathname: "/", search: "", hash: "", origin: "http://127.0.0.1" }, addEventListener: () => {}, parent: null };
global.window.parent = global.window;
const l2 = require("./frontend/app.js");
const out = {
  structured: l2.formatApiError({
    error_code: "ERR_EXEC_CONFLICT",
    message: "run_qa_final 前置不满足：当前 head 缺少终检发布合同",
    user_message: "执行层状态冲突：L2 与 L3 的项目、计划摘要或消息状态不一致，当前操作被拒绝。",
    details: {
      integration_code: "ERR_TOTAL_NOT_COMPLETE",
      blockers: { RELEASE_CONTRACT_REQUIRED: ["v1.0.0"] },
    },
  }, 409),
  seamEvidence: l2.formatApiError({
    error_code: "ERR_EXEC_CONFLICT",
    message: "declare_complete 前置不满足",
    user_message: "执行层状态冲突：L2 与 L3 的项目、计划摘要或消息状态不一致，当前操作被拒绝。",
    details: {
      code: "ERR_SEAM_RECEIPTS_MISSING_OR_FAILED",
      evidence: { blockers: { SEAM_RECEIPTS_MISSING_OR_FAILED: ["XINTEG-STATIC-01"] } },
    },
  }, 409),
  fallbackGeneric: l2.formatApiError({
    error_code: "ERR_EXEC_CONFLICT",
    message: "请求失败",
  }, 409),
};
console.log(JSON.stringify(out));
"""
        l2_out = json.loads(_run_node(l2_script))
        self.assertIn("缺少终检发布合同", l2_out["structured"])
        self.assertIn("RELEASE_CONTRACT_REQUIRED", l2_out["structured"])
        self.assertNotIn("L2 与 L3 的项目、计划摘要或消息状态不一致", l2_out["structured"])
        self.assertIn("跨模块接缝验证未通过", l2_out["seamEvidence"])
        self.assertIn("XINTEG-STATIC-01", l2_out["seamEvidence"])
        self.assertNotIn("L2 与 L3 的项目、计划摘要或消息状态不一致", l2_out["seamEvidence"])
        self.assertIn("执行层状态冲突", l2_out["fallbackGeneric"])

        exec_script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("frontend/execution.js", "utf8");
const makeEl = () => ({ addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [], classList: { add: () => {}, remove: () => {}, toggle: () => {} }, style: {}, dataset: {} });
const ctx = {
  console, setTimeout, clearTimeout, setInterval, clearInterval, Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, RegExp, Error, Promise,
  esc: (s) => String(s ?? ""),
  document: { getElementById: (id) => (id === "execution-board" || id === "execution-status" ? makeEl() : null), addEventListener: () => {}, hidden: false },
  window: { addEventListener: () => {}, location: { pathname: "/execution/", search: "", hash: "", origin: "http://127.0.0.1" } },
  IN_STUDIO: true,
  EXECUTION_ENTRY: true,
  API_BASE: "/execution",
  withApiBase: (u) => u,
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);
const html = ctx.__executionUiTruth__.renderTotalIntegration({
  remote_role: "execution",
  groups: {},
  integration: {
    state: "COLLECTING",
    expected_total: 8,
    expected_merged: 8,
    counts: { merged: 8 },
    packages: [],
    completion_blockers: { RELEASE_CONTRACT_REQUIRED: [] },
    missing_expected_groups: [],
  },
});
console.log(JSON.stringify({ html }));
"""
        ex_out = json.loads(_run_node(exec_script))
        self.assertIn("缺少终检发布合同（需确认发布契约与批准场景）", ex_out["html"])
        self.assertIn("RELEASE_CONTRACT_REQUIRED", ex_out["html"])
        self.assertNotIn("未合流必需组", ex_out["html"])

    def test_integration_code_titles_cover_all_real_backend_wire_values(self) -> None:
        from se_contracts import integration as integ_mod
        from se_contracts import seam_governance as seam_mod

        expected_wire_codes = {
            integ_mod.ERR_TOTAL_NOT_COMPLETE,
            integ_mod.ERR_TOTAL_STATE_CONFLICT,
            integ_mod.ERR_TOTAL_MOCK_NOT_RELEASABLE,
            integ_mod.ERR_TOTAL_DIRTY_PACKAGES,
            integ_mod.ERR_TOTAL_QA_FINAL_STALE,
            integ_mod.ERR_TOTAL_QA_FINAL_NOT_PASSED,
            integ_mod.ERR_TOTAL_QA_CONFIG_UNAVAILABLE,
            integ_mod.ERR_TOTAL_PACKAGE_NOT_FOUND,
            integ_mod.ERR_INTEGRATION_OWNER_DISABLED,
            integ_mod.ERR_REQUIREMENT_DEFECT,
            seam_mod.ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
            seam_mod.ERR_SEAM_RUNNER_DIGEST_UNTRUSTED,
            seam_mod.ERR_SEAM_RECEIPT_INCOMPLETE,
            seam_mod.ERR_SEAM_SCENARIO_DIGEST_MISMATCH,
            seam_mod.ERR_L2_SEAM_RERUN_DISAGREEMENT,
            seam_mod.ERR_SEAM_REWORK_LIMIT_REACHED,
        }
        script = f"""
global.window = {{ location: {{ pathname: "/", search: "", hash: "", origin: "http://127.0.0.1" }}, addEventListener: () => {{}}, parent: null }};
global.window.parent = global.window;
const l2 = require("./frontend/app.js");
const codes = {json.dumps(sorted(expected_wire_codes), ensure_ascii=False)};
const map = l2.INTEGRATION_CODE_TITLES_ZH || {{}};
const results = {{}};
for (const c of codes) {{
  results[c] = {{
    directKey: Object.prototype.hasOwnProperty.call(map, c),
    title: l2.lookupIntegrationCodeTitle(c),
    formattedNoBlockers: l2.formatApiError({{
      error_code: "ERR_EXEC_CONFLICT",
      message: "请求失败",
      user_message: "执行层状态冲突：L2 与 L3 的项目、计划摘要或消息状态不一致，当前操作被拒绝。",
      details: {{ integration_code: c }},
    }}, 409),
  }};
}}
console.log(JSON.stringify(results));
"""
        res = json.loads(_run_node(script))
        for code in sorted(expected_wire_codes):
            entry = res[code]
            self.assertTrue(entry["directKey"], f"INTEGRATION_CODE_TITLES_ZH 缺少真实 wire 键: {code}")
            self.assertTrue(entry["title"], f"lookupIntegrationCodeTitle({code}) 返回空标题")
            self.assertIn(entry["title"], entry["formattedNoBlockers"])
            self.assertNotIn(
                "L2 与 L3 的项目、计划摘要或消息状态不一致",
                entry["formattedNoBlockers"],
                f"wire code {code} 被笼统文案覆盖: {entry['formattedNoBlockers']}",
            )

    def test_item27_qa_final_findings_collecting_reject_async_and_overwrite_code(self) -> None:
        exec_js = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        self.assertIn("body.async = true;", exec_js, "run_qa_final must send async: true for 202 mode")
        self.assertIn("E8_BUILD_OVERWROTE_CANDIDATE", exec_js)
        self.assertIn("renderLastTotalRejectionHtml", exec_js)

        studio_js = (ROOT / "studio_frontend" / "app.js").read_text(encoding="utf-8")
        self.assertIn("E8_BUILD_OVERWROTE_CANDIDATE", studio_js)
        self.assertIn("l2_findings", studio_js)
        self.assertIn("stage_label", studio_js)

        chat_js = (ROOT / "studio_frontend" / "agent_chat.js").read_text(encoding="utf-8")
        self.assertIn('type === "qa_final_stage"', chat_js)

        app_script = """
global.window = { location: { pathname: "/", search: "", hash: "", origin: "http://127.0.0.1" }, addEventListener: () => {}, parent: null };
global.window.parent = global.window;
const l2 = require("./frontend/app.js");
console.log(JSON.stringify({
  title: l2.lookupIntegrationCodeTitle("E8_BUILD_OVERWROTE_CANDIDATE"),
  formatted: l2.formatApiError({ error_code: "ERR_EXEC_CONFLICT", message: "请求失败", details: { integration_code: "E8_BUILD_OVERWROTE_CANDIDATE" } }, 409),
}));
"""
        app_out = json.loads(_run_node(app_script))
        self.assertEqual(app_out["title"], "构建脚本覆写了候选产物文件")
        self.assertIn("构建脚本覆写了候选产物文件", app_out["formatted"])

    def test_live_status_qa_compact_covers_all_contract_qa_final_fields(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        required_new_fields = (
            "reviewer_model",
            "l2_decision",
            "l2_summary",
            "l2_notes",
            "l2_findings",
            "suggested_reject_groups",
        )
        qa_fields = contract["payload_contracts"]["live_status_response"]["qa_final_fields"]
        for field in required_new_fields:
            self.assertIn(field, qa_fields)

        exec_srv = (ROOT / "execution_plane" / "server.py").read_text(encoding="utf-8")
        marker = "qa_compact = {}"
        idx = exec_srv.find(marker)
        self.assertNotEqual(idx, -1, "execution_plane/server.py must construct qa_compact in /live-status")
        end_idx = exec_srv.find("integration_summary = {", idx)
        self.assertNotEqual(end_idx, -1, "execution_plane/server.py must assemble integration_summary after qa_compact")
        qa_compact_block = exec_srv[idx:end_idx]
        missing = [f for f in required_new_fields if f'"{f}"' not in qa_compact_block]
        self.assertEqual(
            missing,
            [],
            f"execution_plane/server.py /live-status qa_compact is missing contract qa_final_fields: {missing}",
        )

    def test_item28_rework_authorization_sync_and_reject_total_autolink(self) -> None:
        exec_js = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        self.assertIn("rework_authorization_required", exec_js)
        self.assertIn("sync_l2_rework", exec_js)
        self.assertIn("syncOrchestratorExecutionForRework", exec_js)
        self.assertIn("/orchestrator/api/projects/", exec_js)
        self.assertIn('action === "reject_total" && !data.replayed', exec_js)
        self.assertIn("同步编排层并重派返工授权", exec_js)

        orch_srv = (ROOT / "orchestrator" / "server.py").read_text(encoding="utf-8")
        self.assertIn("/api/projects/([^/]+)/execution/sync", orch_srv)

    def test_item29_rework_redispatched_and_stale_qa_guards(self) -> None:
        exec_js = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        self.assertIn("rework_redispatched", exec_js)
        self.assertIn("dispatch_blockers", exec_js)
        self.assertIn("missing_active_groups", exec_js)
        self.assertIn("integ.state === \"COLLECTING\" && qa && qa.passed === false && !qa.stale", exec_js)

        studio_js = (ROOT / "studio_frontend" / "app.js").read_text(encoding="utf-8")
        self.assertIn("stale_qa_in_rework", studio_js)
        self.assertIn("旧终检报告已过期", studio_js)

    def test_item30_async_qa_final_clears_progress_notice_on_terminal(self) -> None:
        exec_js = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        self.assertIn("_clearQaFinalProgressState", exec_js)
        self.assertIn("resolveExecutionStatusText", exec_js)
        self.assertIn("isQaFinalActivelyRunning", exec_js)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for live P0 UI/media/wave fixes:
1. Studio static route serves /agent_chat.js with 200 OK & JS MIME type + Range proxy forwarding.
2. execution_plane /artifact-file supports HTTP Range (206/416) and serves SVG without CSP sandbox.
3. studio_frontend/app.js renderAttentionModal skips DOM rebuild when bundle.key is unchanged
   and pre-start readiness guard blocks run-wave/run-next cleanly.
4. autorun_wave auto-selector picks strictly discipline-disjoint groups.
5. ProjectWorkers.reserve queues cleanly with bounded wait before raising busy error.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from execution_plane.ai import ProjectWorkers
from execution_plane.server import (
    ExecutionHTTPServer,
    StandaloneExecutionRuntime,
    _infer_group_remaining_disciplines,
    _parse_byte_range,
    _select_discipline_diverse_groups,
)
from orchestrator.engine import OrchestratorEngine
from se_contracts.schemas import OrchestratorError
from studio.server import StudioHTTPServer

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"


class TestStudioAgentChatAndRangeProxy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ui-media-studio-")
        self.addCleanup(self._tmp.cleanup)
        tmp_root = Path(self._tmp.name)

        # Execution server backing the Range proxy check.
        self.exec_rt = StandaloneExecutionRuntime(
            {"state_root": str(tmp_root / "exec_state"), "integration_owner": "execution"},
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        self.addCleanup(self.exec_rt.close)
        wav_bytes = b"RIFF" + b"\x00" * 4 + b"WAVEfmt " + bytes(range(48))
        self.wav_bytes = wav_bytes
        self.svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><circle cx="16" cy="16" r="10" stroke="#000" fill="none"/></svg>'

        def _fake_get_artifact_file(project_id, *, group_id, task_id, rel_path, version=None):
            if rel_path.endswith(".svg"):
                return self.svg_bytes, "image/svg+xml"
            return self.wav_bytes, "audio/wav"

        self.exec_rt.get_artifact_file = _fake_get_artifact_file  # type: ignore[method-assign]
        self.exec_srv = ExecutionHTTPServer(("127.0.0.1", 0), self.exec_rt, REPO_ROOT / "frontend")
        self.addCleanup(self.exec_srv.server_close)
        self.addCleanup(self.exec_srv.shutdown)
        threading.Thread(target=self.exec_srv.serve_forever, daemon=True).start()
        self.exec_url = f"http://127.0.0.1:{self.exec_srv.server_address[1]}"

        d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
        d_cfg["state_root"] = str(tmp_root / ".deliberation")
        d_cfg["memory_root"] = str(tmp_root / ".deliberation" / "memory")
        d_cfg["handoff_root"] = str(tmp_root / "handoff")
        d_cfg["orchestrator_state_root"] = str(tmp_root / ".orchestrator")
        o_cfg = {
            "handoff_root": str(tmp_root / "handoff"),
            "state_root": str(tmp_root / ".orchestrator"),
            "workspace_root": str(tmp_root / "workspace"),
            "test_mode": {"all_workers_mock": True},
        }
        self.d_eng = DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)
        self.o_eng = OrchestratorEngine(o_cfg, base_dir=REPO_ROOT, force_mock=True)
        self.studio_srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            self.d_eng,
            self.o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_url=self.exec_url,
        )
        self.addCleanup(self.studio_srv.server_close)
        self.addCleanup(self.studio_srv.shutdown)
        threading.Thread(target=self.studio_srv.serve_forever, daemon=True).start()
        self.studio_url = f"http://127.0.0.1:{self.studio_srv.server_address[1]}"

    def test_studio_serves_agent_chat_js_with_js_mime(self) -> None:
        with urlopen(f"{self.studio_url}/agent_chat.js", timeout=10) as resp:
            body = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            self.assertEqual(resp.status, 200)
            self.assertIn("javascript", ctype.lower())
            self.assertIn(b"__studioAgentChat__", body)

    def test_artifact_file_range_and_svg_csp_direct_and_via_studio_proxy(self) -> None:
        qs = "group_id=TG-1&task_id=AUD-001&path=audio/sfx.wav&version=1"
        for base, prefix in (
            (self.exec_url, ""),
            (self.studio_url, "/execution"),
        ):
            # Range request -> 206 Partial Content + Content-Range + Accept-Ranges
            req = Request(
                f"{base}{prefix}/api/projects/{PROJECT}/execution/artifact-file?{qs}",
                headers={"Range": "bytes=0-15"},
            )
            with urlopen(req, timeout=10) as resp:
                chunk = resp.read()
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(
                    resp.headers.get("Content-Range"),
                    f"bytes 0-15/{len(self.wav_bytes)}",
                )
                self.assertEqual(chunk, self.wav_bytes[:16])

            # Unsatisfiable Range -> 416
            bad_req = Request(
                f"{base}{prefix}/api/projects/{PROJECT}/execution/artifact-file?{qs}",
                headers={"Range": f"bytes={len(self.wav_bytes) + 10}-{len(self.wav_bytes) + 20}"},
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(bad_req, timeout=10)
            self.assertEqual(ctx.exception.code, 416)
            self.assertEqual(
                ctx.exception.headers.get("Content-Range"),
                f"bytes */{len(self.wav_bytes)}",
            )

            # SVG CSP must NOT include 'sandbox', must keep script-blocking default-src 'none'
            svg_qs = "group_id=TG-1&task_id=ART-001&path=art/icon.svg&version=1"
            with urlopen(f"{base}{prefix}/api/projects/{PROJECT}/execution/artifact-file?{svg_qs}", timeout=10) as resp:
                data = resp.read()
                csp = resp.headers.get("Content-Security-Policy", "")
                self.assertEqual(resp.status, 200)
                self.assertEqual(data, self.svg_bytes)
                self.assertIn("default-src 'none'", csp)
                self.assertIn("style-src 'unsafe-inline'", csp)
                self.assertIn("img-src data:", csp)
                self.assertNotIn("sandbox", csp.lower())

    def test_parse_byte_range_edge_cases(self) -> None:
        self.assertEqual(_parse_byte_range("", 100), ("none", None))
        self.assertEqual(_parse_byte_range("items=0-5", 100), ("none", None))
        self.assertEqual(_parse_byte_range("bytes=0-15", 100), ("ok", (0, 15)))
        self.assertEqual(_parse_byte_range("bytes=90-", 100), ("ok", (90, 99)))
        self.assertEqual(_parse_byte_range("bytes=-10", 100), ("ok", (90, 99)))
        self.assertEqual(_parse_byte_range("bytes=50-999", 100), ("ok", (50, 99)))
        self.assertEqual(_parse_byte_range("bytes=100-110", 100), ("unsatisfiable", None))
        self.assertEqual(_parse_byte_range("bytes=10-5", 100), ("unsatisfiable", None))
        self.assertEqual(_parse_byte_range("bytes=0-0", 0), ("unsatisfiable", None))


class TestDisciplineDisjointWaveAndQueueing(unittest.TestCase):
    def test_select_disjoint_groups_blocks_mixed_overlap(self) -> None:
        cands = [
            {"group_id": "TG-M05", "discipline": "system", "disciplines": {"system", "art"}},
            {"group_id": "TG-M18", "discipline": "art", "disciplines": {"art"}},
            {"group_id": "TG-M19", "discipline": "audio", "disciplines": {"audio"}},
            {"group_id": "TG-M20", "discipline": "narrative", "disciplines": {"narrative"}},
        ]
        chosen = _select_discipline_diverse_groups(cands, 4)
        chosen_ids = [c["group_id"] for c in chosen]
        self.assertEqual(len(chosen_ids), 3)
        self.assertEqual(set(chosen_ids), {"TG-M05", "TG-M19", "TG-M20"})
        self.assertNotIn("TG-M18", chosen_ids)

    def test_remaining_disciplines_ignores_approved_items(self) -> None:
        grp = {
            "items": {
                "ART-001": {"discipline": "art", "state": "APPROVED"},
                "SYS-002": {"discipline": "system", "state": "EXECUTING"},
                "AUD-001": {"discipline": "audio", "state": "QUEUED"},
            }
        }
        self.assertEqual(_infer_group_remaining_disciplines(grp, None), {"system", "audio"})

    def test_autorun_wave_live_mode_selects_disjoint_groups(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wave-disjoint-")
        self.addCleanup(tmp.cleanup)
        rt = StandaloneExecutionRuntime(
            {"state_root": str(Path(tmp.name) / "state"), "integration_owner": "execution"},
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        # Simulate live mode without making real network calls.
        rt.service.force_mock = False
        rt.get_snapshot = lambda _pid: {  # type: ignore[method-assign]
            "project_id": PROJECT,
            "spec_version": "v1.0.0",
            "paused": False,
            "authorization_revoked": False,
            "plan": {"revision_seq": 1, "groups": []},
            "groups": {
                "TG-M05": {
                    "mutable": True,
                    "items": {
                        "SYS-001": {"discipline": "system", "state": "QUEUED", "can_claim": True},
                        "ART-001": {"discipline": "art", "state": "QUEUED", "can_claim": True},
                    },
                },
                "TG-M18": {
                    "mutable": True,
                    "items": {
                        "ART-002": {"discipline": "art", "state": "QUEUED", "can_claim": True},
                    },
                },
                "TG-M19": {
                    "mutable": True,
                    "items": {
                        "AUD-001": {"discipline": "audio", "state": "QUEUED", "can_claim": True},
                    },
                },
            },
        }
        rt._autorun_group_impl = lambda _pid, *, group_id, **kwargs: {  # type: ignore[method-assign]
            "group_id": group_id,
            "delivered": True,
            "steps": [],
            "errors": [],
            "stopped_reason": None,
        }
        res = rt.autorun_wave(PROJECT, max_parallel_groups=4, approve_pending=False, allow_live=False)
        self.assertIn("TG-M05", res["wave_groups"])
        self.assertIn("TG-M19", res["wave_groups"])
        self.assertNotIn("TG-M18", res["wave_groups"])

    def test_project_workers_reserve_queues_then_times_out_cleanly(self) -> None:
        workers = ProjectWorkers(default_wait_sec=2.0)
        roster = SimpleNamespace(
            producers=[
                SimpleNamespace(id="prod-art-1", discipline="art"),
                SimpleNamespace(id="prod-sys-1", discipline="system"),
            ]
        )
        # Case 1: Brief hold -> second caller waits and acquires cleanly without error.
        spec1, lock1 = workers.reserve("p1", roster, "art")
        acquired = {}

        def _waiter():
            t0 = time.monotonic()
            spec2, lock2 = workers.reserve("p1", roster, "art")
            acquired["spec"] = spec2.id
            acquired["elapsed"] = time.monotonic() - t0
            lock2.release()

        th = threading.Thread(target=_waiter)
        th.start()
        time.sleep(0.15)
        lock1.release()
        th.join(timeout=3.0)
        self.assertFalse(th.is_alive())
        self.assertEqual(acquired.get("spec"), spec1.id)
        self.assertGreaterEqual(acquired.get("elapsed", 0.0), 0.1)

        # Case 2: Held longer than bounded timeout -> still raises exact Chinese busy message.
        _spec_hold, lock_hold = workers.reserve("p1", roster, "art")
        try:
            with self.assertRaises(OrchestratorError) as ctx:
                workers.reserve("p1", roster, "art", wait_timeout=0.08)
            self.assertEqual(ctx.exception.code, "ERR_EXEC_CONFLICT")
            self.assertEqual(ctx.exception.message, "此工种的执行 AI 正忙，请稍后重试。")
        finally:
            lock_hold.release()


class TestAttentionModalRenderGuard(unittest.TestCase):
    def test_attention_modal_skips_rebuild_when_key_unchanged(self) -> None:
        node_script = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const src = fs.readFileSync("studio_frontend/app.js", "utf8");

function makeClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => s.add(x)),
    remove: (...xs) => xs.forEach((x) => s.delete(x)),
    toggle: (x, force) => (force === undefined ? (s.has(x) ? (s.delete(x), false) : (s.add(x), true)) : (force ? s.add(x) : s.delete(x), !!force)),
    contains: (x) => s.has(x),
  };
}

let modalWrites = 0;
let modalHtml = "";
const modal = {
  classList: makeClassList(["hidden"]),
  style: {},
  dataset: {},
  addEventListener() {},
  get innerHTML() { return modalHtml; },
  set innerHTML(v) { modalWrites += 1; modalHtml = String(v); },
};
const strip = {
  classList: makeClassList(["hidden"]),
  className: "",
  innerHTML: "",
  addEventListener() {},
};
const toasts = [];
const toastRoot = {
  classList: makeClassList(),
  style: {},
  dataset: {},
  appendChild(el) {
    const childText = Array.isArray(el._children)
      ? el._children.map((c) => String(c.textContent || "")).join("")
      : "";
    toasts.push({ msg: String(el.textContent || "") || childText, kind: String(el.className || "") });
  },
};
const elements = new Map([
  ["studio-attention-modal", modal],
  ["studio-live-strip", strip],
  ["studio-toast-root", toastRoot],
]);
const doc = {
  hidden: false,
  activeElement: null,
  getElementById: (id) => elements.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => ({
    classList: makeClassList(),
    style: {},
    dataset: {},
    _children: [],
    textContent: "",
    className: "",
    setAttribute() {},
    appendChild(child) { this._children.push(child); },
    addEventListener() {},
    remove() {},
  }),
  addEventListener() {},
};

const apiCalls = [];
const ctx = {
  window: { location: { search: "", origin: "http://127.0.0.1:8080" }, localStorage: { getItem: () => "", setItem() {}, removeItem() {} }, addEventListener() {} },
  document: doc,
  console,
  URLSearchParams,
  Date,
  Math,
  Set,
  Map,
  Array,
  Object,
  Number,
  String,
  Boolean,
  RegExp,
  JSON,
  encodeURIComponent,
  decodeURIComponent,
  setTimeout: () => 0,
  clearTimeout() {},
  setInterval: () => 0,
  fetch: async (url, opts) => {
    apiCalls.push({ url, opts });
    return { ok: true, status: 200, json: async () => ({}), text: async () => "{}" };
  },
};
ctx.globalThis = ctx;

// Expose internal renderAttentionModal/state/handleStudioLiveAction cleanly via appended hook.
const hook = `
globalThis.__attnTest__ = {
  state,
  renderAttentionModal,
  handleStudioLiveAction,
  setToastHook: (fn) => { globalThis.__toastSpy = fn; },
};
`;
// Intercept toast messages by wrapping toast function definition minimally inside VM source.
const instrumented = src
  .replace('  function toast(msg, kind = "ok") {', '  function toast(msg, kind = "ok") { if (globalThis.__toastSpy) globalThis.__toastSpy(msg, kind);')
  .replace(
    'if (typeof document !== "undefined" && typeof window !== "undefined") boot();',
    hook,
  );

vm.runInNewContext(instrumented, ctx, { filename: "studio_frontend/app.js" });
const t = ctx.__attnTest__;
t.setToastHook((msg, kind) => toasts.push({ msg, kind }));

t.state.activeProjectId = "p1";
t.state.liveStatus = {
  project_id: "p1",
  pending_reviews: [
    {
      group_id: "TG-1",
      task_id: "ART-001",
      version: 1,
      title: "主界面图标",
      discipline: "art",
      files: [{ path: "art/icon.svg" }, { path: "audio/click.wav" }],
      acceptance_criteria: [{ ac_id: "AC1", strength: "HARD", text: "清晰可见" }],
    },
  ],
};
t.state.attentionOpen = true;

// First render builds modal HTML once and includes light checkerboard backing on SVG img.
t.renderAttentionModal();
assert.equal(modalWrites, 1);
assert.ok(modalHtml.includes("repeating-conic-gradient"), "SVG img must include contrast checkerboard");
assert.ok(modalHtml.includes("min-height:72px"), "SVG img must include min-height");
assert.ok(!modal.classList.contains("hidden"));

// Repeated poll with unchanged bundle.key must NOT rewrite modal.innerHTML.
t.renderAttentionModal();
t.renderAttentionModal();
assert.equal(modalWrites, 1, "renderAttentionModal must skip DOM rebuild when sig is unchanged");

// Changing version (bundle.key changes) MUST rebuild DOM.
t.state.liveStatus.pending_reviews[0].version = 2;
t.renderAttentionModal();
assert.equal(modalWrites, 2, "renderAttentionModal must rebuild when bundle.key changes");

// Closing resets signature; reopening rebuilds cleanly.
t.state.attentionOpen = false;
t.renderAttentionModal();
assert.equal(t.state.attentionRenderedSig, "");
t.state.attentionOpen = true;
t.renderAttentionModal();
assert.equal(modalWrites, 3);

// Pre-start readiness guard: AWAITING_TECH_CONFIRM blocks run-wave/run-next.
t.state.studioStatus = {
  mode: "live",
  execution_mode: "live",
  models_summary: { enabled_count: 2, has_live_models: true },
  links: [{ project_id: "p1", l2_state: "AWAITING_TECH_CONFIRM" }],
};
await t.handleStudioLiveAction("run-wave", "", "");
assert.equal(apiCalls.length, 0, "must not launch run-wave while AWAITING_TECH_CONFIRM");
assert.ok(toasts.some((x) => x.msg.includes("技术栈")));

// Pre-start readiness guard: live mode with 0 enabled models blocks run-next.
t.state.studioStatus = {
  mode: "live",
  execution_mode: "live",
  models_summary: { enabled_count: 0, has_live_models: false },
  links: [{ project_id: "p1", l2_state: "RUNNING" }],
};
await t.handleStudioLiveAction("run-next", "TG-1", "");
assert.equal(apiCalls.length, 0, "must not launch run-next in live mode with 0 models");
assert.ok(toasts.some((x) => x.msg.includes("模型")));
"""
        # Wrap top-level await in async IIFE for node --input-type=module compatibility.
        wrapped = "(async () => {\n" + node_script.replace("import assert from \"node:assert/strict\";\nimport fs from \"node:fs\";\nimport vm from \"node:vm\";", "") + "\n})().catch((e) => { console.error(e); process.exit(1); });"
        header = 'import assert from "node:assert/strict";\nimport fs from "node:fs";\nimport vm from "node:vm";\n'
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", header + wrapped],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")


if __name__ == "__main__":
    unittest.main()

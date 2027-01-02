"""Single-process L2->L3 release chain for the default execution-owner HTML project.

Deterministic local stub scope (explicitly marked):
- scenario authoring (`author_scenarios_for_sys`) is authored locally with its
  deterministic mock branch so G2 can approve real frozen scenario bytes;
- L3 model calls (producer / reviewer / dispatch / merge / total_qa) go through
  a local loopback OpenAI-compatible endpoint that returns deterministic files
  and PASS judgments; no external network or paid model is used;
- L2/L3 L2-QA model verdicts are a deterministic local PASS stub (no mock
  adapter, no mock reviewer name) in `total_verify` and `total_merger`.

Real, non-stubbed behavior in the same run:
- L2 G1 confirm, G2 `approve_scenarios`, v3 frozen acceptance basis and governed CCR;
- real HTTP E1 dispatch + E8 delivery/receipt between L2 and L3;
- rework (`reject_total`) -> re-production -> re-delivery -> new L2 receipt;
- all required groups merged into one isolated total Git repository;
- real Edge (msedge) entry click via `run_release_entry`, real Node build/smoke;
- real Git fast-forward and release tag creation in the isolated repo;
- L2 `AWAITING_RELEASE` -> `RELEASED` completion projection and idempotency.
"""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import shutil
import tempfile
import threading
import unittest
import yaml
from unittest.mock import patch
from uuid import uuid4

from execution_plane.ai import Roster
from execution_plane.html_release_entry import _browser_executable
from execution_plane.mock_producer import MockWorker
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from execution_plane.service import run_level1_checks_guarded
from execution_plane.total_verify import run_git
from orchestrator.engine import OrchestratorEngine
from se_contracts.hashing import stable_json_sha256
from se_contracts.release_plan import (
    approved_scenario_files,
    published_acceptance_evidence,
)
from se_contracts.scenario_runner import author_scenarios_for_sys
from se_contracts.schemas import Level2Report, OrchestratorError, ProjectState, TaskStatus
from tests.test_handoff_integrity import _rehash_manifest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

CASE = {
    "id": "finish",
    "steps": [{
        "id": "click-finish", "click": "#go", "selector": "#state",
        "before": "playing", "after": "won", "outcome": "win",
    }],
}
INDEX = (
    '<!doctype html>\n<html lang="zh-CN">\n<head>\n'
    '  <meta charset="utf-8" />\n  <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
    '  <title>Isolated HTML game</title>\n  <link rel="stylesheet" href="./styles.css" />\n'
    '</head>\n<body>\n  <main id="app">\n    <h1>Isolated Game</h1>\n'
    '    <button id="go" data-testid="game-start" type="button">Finish</button>\n'
    '    <output id="state" data-testid="game-state" data-game-state="playing">playing</output>\n'
    '    <canvas id="game-canvas" width="320" height="180"></canvas>\n  </main>\n'
    '  <script type="module" src="./src/main.js"></script>\n</body>\n</html>\n'
)
TECH_MAIN = r'''const gameState = { phase: "playing", frames: 0, items: [] };

export function step(dt) {
  gameState.frames += 1;
  if (gameState.phase === "playing" && gameState.frames > 3) {
    gameState.items.push({ id: gameState.frames, at: Number((gameState.frames * dt).toFixed(3)) });
  }
  return gameState;
}

export function render(ctx, canvas) {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = "#1f2428";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = "#f3ede0";
  ctx.font = "14px sans-serif";
  ctx.fillText(`frame ${gameState.frames}`, 12, 24);
}

export function finish() {
  if (gameState.phase !== "playing") return false;
  gameState.phase = "won";
  return true;
}

export function startGame() {
  if (typeof document === "undefined") return gameState;
  if (typeof document.getElementById === "function") {
    const button = document.getElementById("go");
    const output = document.getElementById("state");
    if (button && output) {
      button.addEventListener("click", (event) => {
        if (event.isTrusted && finish()) output.textContent = gameState.phase;
      });
    }
    const canvas = document.getElementById("game-canvas");
    if (canvas && typeof canvas.getContext === "function") {
      const ctx = canvas.getContext("2d");
      if (ctx) render(ctx, canvas);
    }
  }
  return gameState;
}

if (typeof window !== "undefined" && typeof document !== "undefined") {
  window.addEventListener("DOMContentLoaded", () => startGame());
}

export { gameState };
'''
STYLES = "body { margin: 0; background: #1f2428; color: #f3ede0; font-family: sans-serif; }\n#app { padding: 16px; }\n"
BUILD_CHECK = '''import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const errors = [];
for (const rel of ["index.html", "src/main.js", "styles.css", "package.json"]) {
  if (!fs.existsSync(path.join(root, rel))) errors.push(`missing ${rel}`);
}
const res = spawnSync(process.execPath, ["--check", path.join(root, "src", "main.js")], { encoding: "utf8" });
if (res.status !== 0) errors.push(`main.js syntax: ${(res.stderr || "").trim()}`);
console.log(JSON.stringify({ passed: errors.length === 0, errors }));
process.exit(errors.length ? 1 : 0);
'''
SMOKE = '''import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const errors = [];
if (!fs.existsSync(path.join(root, "index.html"))) errors.push("missing index.html");
const main = await import(pathToFileURL(path.join(root, "src", "main.js")).href);
const started = main.startGame();
if (!started) errors.push("startGame returned falsy");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
if (!html.includes("./src/main.js")) errors.push("index does not load main.js");
console.log(JSON.stringify({ passed: errors.length === 0, errors }));
process.exit(errors.length ? 1 : 0);
'''
SCENARIO_STUB = '''import fs from "node:fs";
const file = process.argv[2];
const scenario = file && fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, "utf8")) : null;
console.log(JSON.stringify({ passed: Boolean(scenario), scenario_id: scenario?.scenario_id || "", errors: scenario ? [] : ["missing scenario"] }));
'''
INTEG_MAIN = r'''export const systems = [];
export function adaptPoll(entries, state) {
  return entries.map((entry) => {
    state.nextSeq = Math.max(state.nextSeq || 0, (entry.seq || 0) + 1);
    return { input: entry.id, seq: entry.seq };
  });
}
export function resolveAssetPath(file) {
  return String(file || "").replace(/^game\//, "");
}
export function selectFeedback(items, state, eventId) {
  return (items || []).filter((item) => {
    const when = item.when || {};
    const binds = item.binds || {};
    if (when.event_trigger) return when.event_trigger.event_id === eventId;
    if (binds.event_trigger) return binds.event_trigger.event_id === eventId;
    const cond = when.state_condition;
    if (cond) return (cond.values || []).includes(state[cond.state_id]);
    if (binds.state_id) return state[binds.state_id] === binds.value;
    return false;
  });
}
export function finish() {
  return true;
}
export function startGame() {
  if (typeof document === "undefined") return { systems, started: false };
  let progress = 0;
  if (typeof document.getElementById === "function") {
    const app = document.getElementById("app");
    const canvas = document.getElementById("game-canvas");
    const ctx = canvas && typeof canvas.getContext === "function" ? canvas.getContext("2d") : null;
    const drawFrame = (label, bg) => {
      if (!ctx || !canvas) return;
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = "#f3ede0";
      ctx.font = "14px sans-serif";
      ctx.fillText(label, 12, 24);
    };
    drawFrame("state: playing", "#1f2428");
    if (app && typeof document.createElement === "function" && typeof app.appendChild === "function") {
      const sprite = document.createElement("img");
      sprite.src = resolveAssetPath("game/assets/art/art-001/art-001_01.svg");
      sprite.alt = "art-001";
      sprite.width = 32;
      sprite.height = 32;
      app.appendChild(sprite);
      const audioEl = document.createElement("audio");
      audioEl.src = resolveAssetPath("game/assets/audio/aud-001/aud-001_01.wav");
      audioEl.preload = "auto";
      app.appendChild(audioEl);
    }
    const button = document.getElementById("go");
    const output = document.getElementById("state");
    if (button && output) {
      button.addEventListener("click", (event) => {
        if (!event.isTrusted) return;
        progress += 1;
        const nextState = progress >= 1 ? "won" : "playing";
        output.textContent = nextState;
        output.dataset.gameState = nextState;
        drawFrame(`state: ${nextState} #${progress}`, "#2c5e3b");
      });
    }
  }
  return { systems, started: true };
}
if (typeof window !== "undefined" && typeof document !== "undefined") {
  window.addEventListener("DOMContentLoaded", () => startGame());
}
'''
INTEG_TEST = '''import { existsSync, readFileSync } from "node:fs";
import { adaptPoll, resolveAssetPath, selectFeedback } from "../../src/main.js";
const loadDecl = (rel) => {
  const url = new URL(rel, import.meta.url);
  return existsSync(url) ? JSON.parse(readFileSync(url, "utf8")) : null;
};
const sys001 = loadDecl("../../src/systems/sys-001/sys-001_system.json");
const sys002 = loadDecl("../../src/systems/sys-002/sys-002_system.json");
for (const decl of [sys001, sys002]) {
  if (decl && !Array.isArray(decl.transitions)) process.exit(1);
}
const state = { ST_WATER_CURSE_STAGE: 1, nextSeq: 0 };
const adapted = adaptPoll([{ id: "IN_CONCEAL_DISGUISE", seq: 1 }], state);
if (adapted[0].input !== "IN_CONCEAL_DISGUISE" || adapted[0].seq !== 1) process.exit(1);
if (resolveAssetPath("game/assets/art/x.svg") !== "assets/art/x.svg") process.exit(1);
const picked = selectFeedback(
  [{ line_id: "L1", when: { state_condition: { state_id: "ST_WATER_CURSE_STAGE", values: [1] } } }],
  state, null);
if (picked.length !== 1) process.exit(1);
console.log("integ runtime integration ok");
'''
INTEG_SMOKE = '''globalThis.window = { addEventListener() {} };
globalThis.document = {};
const main = await import("../../src/main.js");
const started = main.startGame();
if (!started || started.started !== true) process.exit(1);
console.log("integ runtime dom smoke ok");
'''


def _custom_tech_files():
    pkg = {
        "name": "isolated-html5-game", "version": "0.1.0", "private": True, "type": "module",
        "scripts": {
            "build": "node tools/build_check.mjs",
            "test": "node tools/run_smoke_tests.mjs",
            "replay": "node tools/scenario_replay.mjs",
        },
    }
    return {
        "game/index.html": INDEX,
        "game/src/main.js": TECH_MAIN,
        "game/styles.css": STYLES,
        "game/package.json": json.dumps(pkg, ensure_ascii=False, indent=2) + "\n",
        "game/tools/build_check.mjs": BUILD_CHECK,
        "game/tools/run_smoke_tests.mjs": SMOKE,
        "game/tools/scenario_replay.mjs": SCENARIO_STUB,
    }


def _custom_integ_files():
    return {
        "game/src/main.js": INTEG_MAIN,
        "game/index.html": INDEX,
        "game/tests/integration/runtime_integration.test.mjs": INTEG_TEST,
        "game/tests/integration/main_dom_smoke.test.mjs": INTEG_SMOKE,
    }


class _StubModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if (self.path != "/v1/chat/completions"
                or self.headers.get("Authorization") != "Bearer local-test-key"):
            self.send_error(401)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = payload["model"]
        context = json.loads(payload["messages"][1]["content"])
        self.server.calls.append((model, context.get("task_id"), context.get("kind")))
        if model == "dispatch":
            group = context["groups"][0]
            workers = {agent["discipline"]: agent["id"] for agent in context["producers"]}
            result = {
                "group_id": group["group_id"],
                "reason": "deterministic dispatch",
                "assignments": {task["task_id"]: workers[task["discipline"]] for task in group["tasks"]},
            }
        elif model == "merge":
            order = []
            items = context["items"]
            while len(order) < len(items):
                order.extend(
                    tid for tid, item in items.items()
                    if tid not in order and set(item["depends_on"]) <= set(order)
                )
            result = {"order": order, "summary": "deterministic merge order"}
        elif model.startswith("review-"):
            result = {"passed": True, "reason": "deterministic local stub review"}
        elif "source" in context:
            result = {"summary": "runtime index loading from approved source digest"}
        else:
            task_id = str(context.get("task_id") or "")
            bases = context.get("total_write_scope_base_sha256") or {}

            def entry_for(path, raw):
                item = {"path": path, "base64": base64.b64encode(raw).decode()}
                if path in bases:
                    item["base_sha256"] = bases[path]
                return item

            if task_id == "TECH-001":
                files = [
                    entry_for(path, text.encode("utf-8"))
                    for path, text in _custom_tech_files().items()
                ]
            elif task_id == "INTEG-RUNTIME":
                files = [
                    entry_for(path, text.encode("utf-8"))
                    for path, text in _custom_integ_files().items()
                ]
            else:
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    manifest = MockWorker("test").run(context, root, 30).manifest
                    files = []
                    for entry in manifest.files:
                        raw = (root / entry.path).read_bytes()
                        if entry.path.endswith(".json") and context.get("kind") == "SYS":
                            try:
                                obj = json.loads(raw.decode("utf-8"))
                                if isinstance(obj, dict):
                                    obj.pop("mock_produced", None)
                                    obj.pop("verification_mode", None)
                                raw = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
                            except Exception:
                                pass
                        files.append(entry_for(entry.path, raw))
            result = {"files": files}
        response = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class TestSingleChainRelease(unittest.TestCase):
    def test_execution_owner_single_project_release_chain(self):
        browser = _browser_executable(None)
        if "msedge" not in Path(browser).name.lower():
            self.skipTest(f"需要真实 Edge 浏览器，当前找到: {browser}")
        old_key = os.environ.get("SE_EXEC_TEST_API_KEY")
        os.environ["SE_EXEC_TEST_API_KEY"] = "local-test-key"
        self.addCleanup(self._restore_env, old_key)

        base = Path(tempfile.mkdtemp(prefix="single_chain_release_"))
        self.addCleanup(self._cleanup_base, base)
        fixture = base / "handoff" / PROJECT / SPEC
        shutil.copytree(FIXTURE, fixture)
        requirements = fixture / "requirements" / "audio_requirements.yaml"
        audio = yaml.safe_load(requirements.read_text(encoding="utf-8"))
        audio["stage_deliverables"][0]["acceptance_criteria"].append(
            "[TARGET range=2~4] 环境提示间隔目标为 3 秒。")
        requirements.write_text(yaml.safe_dump(audio, allow_unicode=True, sort_keys=False), encoding="utf-8")
        _rehash_manifest(fixture)
        provider = ThreadingHTTPServer(("127.0.0.1", 0), _StubModelHandler)
        provider.calls = []
        provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
        provider_thread.start()
        pbase = f"http://127.0.0.1:{provider.server_port}"
        engine_port = _free_port()
        eng_cfg = {
            "state_root": str(base / "orch"),
            "workspace_root": str(base / "ws"),
            "execution_url": f"http://127.0.0.1:{engine_port}",
            "shared_blob_dir": str(base / "shared_blobs"),
            "delegation": {"target_branch": "new-SE"},
            "delegated_git_root": str(base / "exec" / "total_integration"),
            "ingest": {"auxiliary_files": "compat"},
            "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
            "envelope_policy": {PROJECT: {"enabled": True, "task_kinds": ["AUD"]}},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
            "qa_verifier": {
                "mode": "api", "provider": "compatible", "api_base": pbase + "/v1",
                "model": "l2-stub", "api_key_env": "SE_EXEC_TEST_API_KEY", "vision": True,
            },
        }
        engine = OrchestratorEngine(eng_cfg, base_dir=ROOT, force_mock=False)
        self.assertEqual(engine.integration_owner, "execution")
        self.assertFalse(engine.is_mock_mode())
        session, _mode = engine.load_project(fixture, engine_plugin_id="html5-web")
        pid = session.project_id
        engine.apply_gate_decision(pid, "G1", {
            "action": "confirm", "tech_profile": session.tech_profile.model_dump(mode="json")})

        def author_locally(*args, **kwargs):
            kwargs["is_mock_mode"] = True
            return author_scenarios_for_sys(*args, **kwargs)

        with patch("orchestrator.engine.author_scenarios_for_sys", side_effect=author_locally):
            proposal = engine.dispatch_ready_groups(pid)
        self.assertTrue(proposal.get("scenario_approval_required"), proposal)
        self.assertEqual(proposal.get("dispatched_groups"), [])
        approved_files = proposal.get("scenario_files") or {}
        self.assertTrue(approved_files)
        with self.assertRaises(Exception):
            engine.apply_gate_decision(pid, "G2", {
                "action": "approve_scenarios", "manifest_sha256": "0" * 64})
        engine.apply_gate_decision(pid, "G2", {
            "action": "approve_scenarios", "manifest_sha256": proposal["manifest_sha256"]})
        state = engine._load_e1_e8_state(engine.get_session(pid))
        published = state["plan"]["published_plan"]
        self.assertEqual(published["plan_version"], 2)
        basis = published["acceptance"]["acceptance_basis"]
        self.assertEqual(basis["schema_version"], "acceptance-basis/v3")
        self.assertTrue(basis["envelope_policy"]["enabled"])
        self.assertEqual(basis["acceptance_contract_sha256"], stable_json_sha256(basis["acceptance_contract"]))
        self.assertEqual(set(approved_scenario_files(published)), set(approved_files))
        required = sorted(gid for gid, entry in published["groups"].items() if entry.get("required"))
        self.assertEqual(required, [
            "TG-BOOTSTRAP-TECH", "TG-GDD-M01", "TG-GDD-M02", "TG-INTEG-RUNTIME"])

        contract_cfg = {
            "project_id": pid, "spec_version": SPEC, "approval_id": "isolated-approval",
            "plan_sha256": published["plan_sha256"],
            "scenario_files": {}, "scenario_sha256": stable_json_sha256({}),
            "required_groups": required, "optional_groups": [],
            "engine": "html5-web", "html_cases": [CASE],
            "browser_executable": browser,
        }
        exec_rt = StandaloneExecutionRuntime({
            "state_root": str(base / "exec"),
            "handoff_root": str(base / "handoff"),
            "execution_http_bridge": True,
            "shared_blob_dir": str(base / "shared_blobs"),
            "delegation": {"target_branch": "new-SE"},
            "total_release_contracts": [contract_cfg],
            "execution_reconcile_interval_seconds": 0,
        }, base_dir=ROOT, force_mock=False)
        self.assertEqual(exec_rt.integration_owner, "execution")
        self.addCleanup(exec_rt.close)
        roster = Roster.defaults().model_dump()
        roster["mode"] = "api"
        settings = {"provider": "compatible", "api_base": pbase + "/v1",
                    "api_key_env": "SE_EXEC_TEST_API_KEY"}
        for agent in roster["producers"]:
            agent.update(settings, model=f"producer-{agent['id']}", adapter="api")
        for role, agent in roster["reviewers"].items():
            agent.update(settings, model=f"review-{role}", adapter="api")
        for role in ("dispatch", "merge"):
            roster[role].update(settings, model=role, adapter="api")
        roster["total_qa"].update(settings, model="total-qa", adapter="api")
        exec_rt.set_default_roster(roster)

        server = ExecutionHTTPServer(("127.0.0.1", engine_port), exec_rt, ROOT / "frontend")
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        def deterministic_l2(*args, **kwargs):
            return Level2Report(
                decision="PASS", reviewer_model="local-deterministic-stub",
                findings=[], notes="deterministic local model stub")

        patchers = [
            patch("execution_plane.total_verify.run_level2_qa", side_effect=deterministic_l2),
            patch("execution_plane.total_merger.run_level2_qa", side_effect=deterministic_l2),
            patch("orchestrator.engine.author_scenarios_for_sys", side_effect=author_locally),
        ]
        for pch in patchers:
            pch.start()
        try:
            self.assertEqual(engine.channel.mode, "http")
            self.assertTrue(engine.channel.base_url.startswith("http://127.0.0.1:"))

            def cmd(action, **fields):
                body = {"command_id": str(uuid4()), "spec_version": SPEC, **fields}
                return exec_rt.apply_command(pid, action, body)

            def deliver_group(gid, *, activate=True):
                ar = exec_rt.autorun_group(
                    pid, group_id=gid, approve_pending=True, max_workers=1)
                self.assertTrue(ar.get("delivered"), (gid, ar.get("errors"), ar))
                exec_rt.poll_protocol(pid)
                synced = engine.sync_execution(pid)
                self.assertIn(gid, synced.get("received_deliveries") or [], synced)
                rec = engine.receive_e8_package(pid, gid)
                self.assertEqual(rec.get("verdict"), "TECH_ACCEPTED", rec)
                self.assertEqual(rec.get("verification_mode"), "delegated_receipt", rec)
                self.assertTrue(rec.get("merge_audit_receipt"))
                engine.sync_execution(pid)
                if activate:
                    act = engine.activate_milestone(pid, gid)
                    self.assertEqual(act.get("status"), "MILESTONE_ACTIVE", act)
                    engine.sync_execution(pid)
                return rec

            first = engine.dispatch_ready_groups(pid)
            self.assertEqual(first.get("dispatched_groups"), ["TG-BOOTSTRAP-TECH"], first)
            self.assertIn(pid, exec_rt._sessions)
            self.assertEqual(
                exec_rt.get_snapshot(pid)["plan"]["graph_sha256"], published["plan_sha256"])

            processed = {}
            boot = "TG-BOOTSTRAP-TECH"
            first_boot = deliver_group(boot)
            processed[boot] = first_boot
            audio_gid, audio_tid = "TG-GDD-M01", "AUD-001"
            dispatched = engine.dispatch_ready_groups(pid, group_id=audio_gid)
            self.assertEqual(dispatched["dispatched_groups"], [audio_gid], dispatched)
            group = exec_rt.get_snapshot(pid)["groups"][audio_gid]
            stale_auth = group["manifest"]["authorization_id"]
            stale_fields = {"authorization_id": stale_auth, "group_id": audio_gid, "task_id": audio_tid}
            with patch("execution_plane.service.CLAIM_SECONDS", 0):
                expired = cmd("claim", expected_revision=group["items"][audio_tid]["state_revision"], **stale_fields)
            item = expired["groups"][audio_gid]["items"][audio_tid]
            with self.assertRaises(OrchestratorError) as expired_lease:
                cmd("submit", expected_revision=item["state_revision"], claim_token=item["claim"]["token"],
                    generation=item["claim"]["generation"], **stale_fields)
            self.assertEqual(expired_lease.exception.details["reason"], "claim_expired")
            stale_submission = {"expected_revision": item["state_revision"],
                                "claim_token": item["claim"]["token"],
                                "generation": item["claim"]["generation"], **stale_fields}
            # 先让旧授权组完成一次生效交付（释放 L2 预算预留），再重开活动前驱，
            # 使该组的上游生效回执发生漂移并验证定向重签闭环。
            first_audio = deliver_group(audio_gid)
            self.assertEqual(first_audio["verdict"], "TECH_ACCEPTED", first_audio)

            before_rework = exec_rt.get_snapshot(pid)["integration"]["rework_generation"]
            with self.assertRaises(OrchestratorError) as unknown_attribution:
                cmd("reject_total", rejected_by="isolated-test", audit_id="unattributed",
                    reason="No verified attribution")
            self.assertEqual(unknown_attribution.exception.details["reason"], "attribution_required")
            unchanged = exec_rt.get_snapshot(pid)
            self.assertEqual(unchanged["integration"]["rework_generation"], before_rework)
            self.assertEqual(unchanged["groups"][boot]["delivery"]["package_sha256"], first_boot["package_sha256"])
            rejected = cmd(
                "reject_total", rejected_by="isolated-test", audit_id="rework-1",
                reason="deterministic revision of the active predecessor",
                rejected_task_ids=["TECH-001"])
            self.assertEqual(rejected["integration_action"]["status"], "REWORK")
            rework_generation = rejected["integration"]["rework_generation"]
            self.assertGreater(rework_generation, before_rework)
            self.assertEqual(rework_generation, before_rework + 1)
            resynced = engine.sync_execution(pid)
            self.assertIn(boot, resynced.get("rework_groups") or [], resynced)
            self.assertEqual(resynced["rework_redispatched"][boot]["dispatched_groups"], [boot], resynced)
            exec_rt.poll_protocol(pid)

            second_boot = deliver_group(boot, activate=True)
            self.assertEqual(second_boot["verdict"], "TECH_ACCEPTED")
            self.assertNotEqual(second_boot["package_sha256"], first_boot["package_sha256"])
            self.assertNotEqual(second_boot["candidate_commit"], first_boot["candidate_commit"])
            processed[boot] = second_boot

            with self.assertRaisesRegex(OrchestratorError, "上游生效回执已改变"):
                cmd("submit", **stale_submission)
            drift = engine.sync_execution(pid)
            self.assertEqual(drift["l3_projection_issues"][audio_gid]["reason"], "upstream_receipt_drift")
            self.assertNotIn(audio_gid, drift.get("rework_groups") or [])
            previous_plan_sha256 = published["plan_sha256"]
            reset = cmd("reject_total", rejected_by="isolated-test", audit_id="upstream-drift-1",
                        reason="Reissue the dispatched group against the accepted predecessor",
                        rejected_group_ids=[audio_gid])
            self.assertEqual(reset["integration_action"]["rework"]["affected_groups"], [audio_gid])
            rework_generation = reset["integration"]["rework_generation"]
            recovered = engine.sync_execution(pid)
            self.assertEqual(recovered.get("rework_groups"), [audio_gid], recovered)
            self.assertEqual(recovered["rework_redispatched"][audio_gid]["dispatched_groups"], [audio_gid], recovered)
            group = exec_rt.get_snapshot(pid)["groups"][audio_gid]
            self.assertEqual(group["manifest"]["graph_sha256"], previous_plan_sha256)
            self.assertEqual(group["manifest"]["groups"][0]["approved_upstream"][boot]["package_sha256"],
                             second_boot["package_sha256"])
            with self.assertRaises(OrchestratorError):
                cmd("submit", **stale_submission)
            original_auth = group["manifest"]["authorization_id"]
            self.assertNotEqual(original_auth, stale_auth)
            auth_fields = {"authorization_id": original_auth, "group_id": audio_gid, "task_id": audio_tid}
            claimed = cmd("claim", expected_revision=group["items"][audio_tid]["state_revision"], **auth_fields)
            item = claimed["groups"][audio_gid]["items"][audio_tid]

            def local_failed_check(*args, **kwargs):
                report = run_level1_checks_guarded(*args, **kwargs)
                return report.model_copy(update={"passed": False, "failed_checks": ["Fixture timing mismatch"]})

            with patch("execution_plane.service.run_level1_checks_guarded", side_effect=local_failed_check):
                failed_attempt = cmd("submit", expected_revision=item["state_revision"],
                                     claim_token=item["claim"]["token"], generation=item["claim"]["generation"],
                                     **auth_fields)
            group = failed_attempt["groups"][audio_gid]
            artifact = group["items"][audio_tid]["artifact"]
            check = next(record["check_id"] for record in artifact["checks"] if record["result"] == "FAIL")
            file = artifact["files"][0]
            target = basis["acceptance_contract"]["tasks"][audio_tid][-1]
            request = {
                "task_id": audio_tid, "request_id": str(uuid4()), "ac_id": target["ac_id"],
                "source_req_id": audio_tid, "source_ac_id": target["source_ac_id"],
                "acceptance_basis_sha256": published["acceptance"]["acceptance_basis_sha256"],
                "acceptance_contract_sha256": basis["acceptance_contract_sha256"],
                "original_standard": target["observable_statement"],
                "proposed_standard": "环境提示间隔目标为 5 秒。",
                "change_type": "IN_ENVELOPE_TARGET", "attempt": artifact["version"], "attempt_count": 1,
                "replacement_verification": "核验提示间隔。", "preserved_invariants": "保留音效事件及限制。",
                "risk_and_impact": "单个环境提示。", "reproduction": "本地替身产生可定位的失败记录。",
                "attempted_solutions": ["按固定夹具生成音效。"],
                "evidence": [{"check_id": check, "path": file["path"], "sha256": file["sha256"]}],
            }
            cmd("criteria_change_request", expected_revision=group["state_revision"],
                request=request, **auth_fields)
            engine.sync_execution(pid)
            denied = engine.criteria_change_requests(pid)[request["request_id"]]
            self.assertEqual(denied["envelope_check"], "target_outside_range")
            self.assertEqual(denied["status"], "AWAITING_DECISION")
            engine.reject_criteria_change(pid, request["request_id"], "isolated-test", "超出 L1 范围")
            group = exec_rt.get_snapshot(pid)["groups"][audio_gid]
            request = {**request, "request_id": str(uuid4()), "proposed_standard": "环境提示间隔目标为 4 秒。"}
            cmd("criteria_change_request", expected_revision=group["state_revision"], request=request, **auth_fields)
            switched = engine.sync_execution(pid)
            self.assertEqual(switched["rework_redispatched"][audio_gid]["dispatched_groups"], [audio_gid], switched)
            grant = exec_rt.get_snapshot(pid)["groups"][audio_gid]
            self.assertNotEqual(grant["manifest"]["authorization_id"], original_auth)
            revised = exec_rt.service.release_plan(pid, SPEC)["published_plan"]
            self.assertNotEqual(revised["plan_sha256"], published["plan_sha256"])
            before = basis["scenario_approval"]
            after = revised["acceptance"]["acceptance_basis"]["scenario_approval"]
            self.assertEqual({k: v for k, v in before.items() if k != "version"},
                             {k: v for k, v in after.items() if k != "version"})
            self.assertEqual(engine.criteria_change_requests(pid)[request["request_id"]]["status"], "APPROVED")
            published = revised
            processed[audio_gid] = deliver_group(audio_gid)

            revised_state = engine._load_e1_e8_state(engine.get_session(pid))
            revised_plan = revised_state["plan"]["published_plan"]
            revised_grant = revised_state["dispatched"][audio_gid]
            withdrawn = engine.withdraw_criteria_change(
                pid, request["request_id"], actor="isolated-director",
                signature="isolated-human-signature", reason="人工撤回已生效的包络内调标",
                expected_plan_sha256=revised_plan["plan_sha256"],
                expected_acceptance_basis_sha256=revised_plan["acceptance"]["acceptance_basis_sha256"],
                authorization_id=revised_grant["authorization_id"], group_id=audio_gid)
            self.assertEqual(withdrawn["status"], "WITHDRAWN")
            self.assertEqual(withdrawn["withdrawal"]["kind"], "withdrawal")
            self.assertEqual(withdrawn["withdrawal"]["actor"], "isolated-director")
            self.assertEqual(withdrawn["withdrawal"]["signature"],
                             "isolated-human-signature")
            self.assertEqual(withdrawn["withdrawal"]["plan_sha256_after"],
                             withdrawn["plan_sha256"])
            withdrawn_plan = withdrawn["plan_sha256"]
            self.assertNotEqual(withdrawn_plan, revised_plan["plan_sha256"])
            resynced_withdraw = engine.sync_execution(pid)
            self.assertIn(audio_gid, resynced_withdraw.get("rework_groups") or [], resynced_withdraw)
            self.assertEqual(
                resynced_withdraw["rework_redispatched"][audio_gid]["dispatched_groups"],
                [audio_gid], resynced_withdraw)
            processed[audio_gid] = deliver_group(audio_gid)
            self.assertEqual(engine.criteria_change_requests(pid)[
                request["request_id"]]["status"], "WITHDRAWN")
            published = engine._load_e1_e8_state(engine.get_session(pid))[
                "plan"]["published_plan"]
            self.assertEqual(published["plan_sha256"], withdrawn_plan)

            guard = 0
            while len(processed) < len(required) and guard < 12:
                guard += 1
                dispatched = engine.dispatch_ready_groups(pid)
                gids = dispatched.get("dispatched_groups") or []
                self.assertTrue(gids, (processed, dispatched))
                for gid in gids:
                    processed[gid] = deliver_group(gid, activate=True)
            self.assertEqual(sorted(processed), required)
            self.assertEqual(
                {r["verification_mode"] for r in processed.values()},
                {"delegated_receipt"})

            declared = cmd("declare_complete", declared_by="isolated-test")
            self.assertEqual(declared["integration_action"]["status"], "DECLARED")
            qa = cmd("run_qa_final", triggered_by="isolated-test", actor="isolated-test")
            self.assertEqual(qa["integration_action"]["status"], "PASSED")
            report_summary = qa["integration_action"]["qa_final"]
            self.assertTrue(report_summary["passed"])
            self.assertTrue(report_summary["release_eligible"])
            self.assertEqual(report_summary["verification_mode"], "real")
            self.assertEqual(report_summary["blocking_reasons"], [])
            self.assertEqual(report_summary["release_blockers"], [])

            snap = exec_rt.get_snapshot(pid)
            integration = snap["integration"]
            self.assertEqual(integration["state"], "AWAITING_TOTAL_ACCEPTANCE")
            self.assertEqual(integration["rework_generation"], rework_generation)
            self.assertEqual(integration["counts"]["merged"], 4)
            self.assertEqual(integration["counts"]["rejected"], 0)
            merger = exec_rt.service._get_total_merger()
            latest_packages = {}
            for row in merger.store.list_packages(pid, SPEC):
                latest_packages[row["group_id"]] = row
            for gid in required:
                self.assertTrue(latest_packages.get(gid), gid)
                self.assertEqual(latest_packages[gid]["status"], "MERGED", latest_packages[gid])
                self.assertEqual(
                    (latest_packages[gid].get("receipt") or {}).get("verification_mode"),
                    "real")
            evidence = published_acceptance_evidence(published)
            for gid in required:
                proof = latest_packages[gid]["receipt"]["release_receipt"]
                self.assertEqual(proof["acceptance_basis_sha256"], evidence["acceptance_basis_sha256"])
            boot_receipt = latest_packages[boot]["receipt"]
            self.assertEqual(boot_receipt["release_receipt"]["origin"], "audit_backfill")
            self.assertEqual(boot_receipt["release_receipt"]["authorization"],
                             boot_receipt["backfill_previous_receipt"]["release_receipt"]["authorization"])
            self.assertNotEqual(
                boot_receipt["release_receipt"]["acceptance_basis_sha256"],
                boot_receipt["backfill_previous_receipt"]["release_receipt"]["acceptance_basis_sha256"])
            self.assertEqual(
                integration["qa_final"]["acceptance_basis_sha256"],
                evidence["acceptance_basis_sha256"])
            self.assertEqual(integration["qa_final"]["plan_sha256"], published["plan_sha256"])

            l2_awaiting = engine.sync_execution(pid)
            self.assertEqual(l2_awaiting["project_state"], "AWAITING_RELEASE")
            self.assertTrue(l2_awaiting["l3_qa_sync"]["completed"])

            accepted = cmd("accept_total", approved_by="isolated-test", audit_id="accept-1")
            self.assertEqual(accepted["integration_action"]["status"], "RELEASED")
            final_delivery = exec_rt.service._get_total_merger().final_delivery(pid, SPEC)
            self.assertIsNotNone(final_delivery)
            final_report = final_delivery.qa_final_report
            self.assertIsNotNone(final_report)
            self.assertTrue(final_report.release_eligible)
            self.assertEqual(final_report.acceptance_basis_sha256,
                             evidence["acceptance_basis_sha256"])
            release_evidence = (final_report.model_extra or {}).get("release_evidence") or {}
            self.assertEqual(release_evidence.get("entry"), "game/index.html")
            self.assertEqual(release_evidence.get("entry_result"), "PASS")
            self.assertEqual(release_evidence.get("steps"), [
                {"case": "finish", "step": "click-finish", "outcome": "win"}])
            self.assertEqual(final_report.rework_generation, rework_generation)

            git = merger._git(pid, SPEC)
            repo = merger.repo_path(pid, SPEC)
            tag = final_delivery.release_tag
            self.assertEqual(tag, "release/v1.0.0")
            self.assertEqual(
                run_git(git, ["rev-parse", f"refs/tags/{tag}^{{commit}}"]),
                final_report.head_commit)
            self.assertEqual(run_git(git, ["rev-parse", "main"]), final_report.head_commit)
            self.assertEqual(run_git(git, ["status", "--porcelain"]), "")
            self.assertEqual(run_git(git, ["tag", "--list"]).splitlines(), [tag])
            integ_receipt = next(
                receipt for receipt in final_delivery.package_receipts
                if receipt.group_id == "TG-INTEG-RUNTIME")
            self.assertEqual(
                run_git(git, ["show", "-s", "--format=%s", f"refs/tags/{tag}"]),
                f"[{SPEC}] TG-INTEG-RUNTIME: total-merge TG-INTEG-RUNTIME "
                f"{integ_receipt.package_sha256[:12]}")
            self.assertTrue((Path(repo) / "game" / "index.html").is_file())

            l2_released = engine.sync_execution(pid)
            self.assertEqual(l2_released["project_state"], "RELEASED")
            self.assertTrue(l2_released["l3_qa_sync"]["changed"])
            session_after = engine.get_session(pid)
            self.assertEqual(session_after.project_state, ProjectState.RELEASED)
            self.assertEqual(session_after.tasks["QA-FINAL"].state, TaskStatus.SUCCEEDED)
            self.assertTrue(session_after.qa_final_report_ref)
            report_path = engine.store.project_dir(pid) / session_after.qa_final_report_ref
            projected = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(projected["acceptance_basis_sha256"],
                             evidence["acceptance_basis_sha256"])
            self.assertEqual(projected["source"], "l3_execution_snapshot")
            l2_again = engine.sync_execution(pid)
            self.assertEqual(l2_again["project_state"], "RELEASED")
            self.assertFalse(l2_again["l3_qa_sync"]["changed"])
            self.assertTrue(any(m == "producer-system" or m.startswith("producer-")
                                for m, _tid, _kind in provider.calls))
            self._verified_release = True
            if os.environ.get("SE_TEST_PRINT_EVIDENCE") == "1":
                print(json.dumps({
                    "project": pid, "integration_owner": "execution", "transport": "http",
                    "plan_version": published["plan_version"], "plan_sha256": published["plan_sha256"],
                    "acceptance_basis_sha256": evidence["acceptance_basis_sha256"],
                    "scenarios_sha256": evidence["scenarios_sha256"],
                    "head_commit": final_report.head_commit, "head_tree": final_report.head_tree,
                    "release_tag": tag, "merged_groups": required, "rework_generation": rework_generation,
                    "entry_result": release_evidence["entry_result"], "steps": release_evidence["steps"],
                    "l2_state": session_after.project_state.value, "model_evidence": "deterministic_stubs",
                    "repo": str(repo), "l2_report": str(report_path),
                }, ensure_ascii=False))
        finally:
            for pch in patchers:
                pch.stop()
            server.shutdown()
            server.server_close()
            th.join(timeout=5)
            provider.shutdown()
            provider.server_close()
            provider_thread.join(timeout=5)

    @staticmethod
    def _restore_env(old):
        if old is None:
            os.environ.pop("SE_EXEC_TEST_API_KEY", None)
        else:
            os.environ["SE_EXEC_TEST_API_KEY"] = old

    def _cleanup_base(self, base: Path):
        if not getattr(self, "_verified_release", False) or os.environ.get("SE_TEST_KEEP_RELEASE_REPO") != "1":
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    import unittest

    unittest.main()

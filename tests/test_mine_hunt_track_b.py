"""Regression tests for Track B mine fixes:
1. Unified INTEG-RUNTIME HTML5 write scope (no gdd-m01 / sys-001/002 traps)
2. Authoritative scenario_replay.mjs template in deterministic tech_scaffold
3. rule_runtime.mjs numeric delta regex for non-numeric '-'/'+' strings
4. html5_media_runtime.mjs audio preload/counters & deriveActiveGameState aliases/mapper
5. html_release_entry.py DevToolsActivePort empty-file race, audio_assets_wired, generic HUD/input probe
6. asset_synth.py auto-bound missing_events filename collision & scope guard
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import wave

import yaml

from execution_plane import asset_synth
from execution_plane.html_release_entry import (
    _HUD_SELECTORS,
    _browser_executable,
    _open_html_session,
    probe_html_playability,
)
from execution_plane.integ_runtime import (
    FORBIDDEN_PATHS,
    RULE_RUNTIME_TEMPLATE,
    HTML5_MEDIA_RUNTIME_TEMPLATE,
    WRITE_SCOPE,
    collect_reference,
    static_violations,
    runtime_write_scope,
)
from se_contracts import integ_runtime_contract
from se_contracts.release_plan import RUNTIME_SCOPE, runtime_scope_for, runtime_task
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError, TaskKind
from se_contracts.tech_scaffold import _render_scenario_replay_mjs, build_deterministic_web_tech_scaffold
from se_contracts.write_scope import is_path_allowed

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""


def _run_node(script: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="se_track_b_") as tmp:
        fp = Path(tmp) / "run.mjs"
        fp.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [NODE, str(fp)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout.strip().splitlines()[-1])


def _minimal_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 400)
    return buf.getvalue()


def _minimal_svg() -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">'
        '<rect width="32" height="32" fill="#38bdf8"/></svg>'
    )


def _find_browser() -> str | None:
    try:
        return _browser_executable(None)
    except RuntimeError:
        return None


class TestUnifiedIntegRuntimeScope(unittest.TestCase):
    def test_all_scope_sources_match_and_allow_arbitrary_modules(self) -> None:
        self.assertEqual(list(RUNTIME_SCOPE), WRITE_SCOPE)
        self.assertEqual(integ_runtime_contract.WRITE_SCOPE, WRITE_SCOPE)
        self.assertEqual(list(runtime_scope_for("html5-web")), WRITE_SCOPE)
        self.assertEqual(runtime_write_scope("html5-web"), WRITE_SCOPE)
        self.assertEqual(runtime_task(["SYS-SHIP-01"], engine="html5-web").writable_paths, WRITE_SCOPE)
        self.assertIn("game/src/modules/", WRITE_SCOPE)
        self.assertNotIn("game/src/modules/gdd-m01/", WRITE_SCOPE)

        # Backwards compatible with xiyou gdd-m01 AND open to arbitrary new GDD module IDs.
        for allowed in (
            "game/src/modules/gdd-m01/runtime_core.js",
            "game/src/modules/gdd-ship/ship_core.js",
            "game/src/modules/gdd-core/rules.js",
        ):
            self.assertTrue(is_path_allowed(allowed, WRITE_SCOPE), allowed)

        # Platform-managed and read-only directories remain blocked.
        for blocked in (
            "game/src/platform/rule_runtime.mjs",
            "game/tools/rule_runtime.mjs",
            "game/src/systems/sys-ship/sys-ship_system.json",
            "game/src/generated/audio_index.json",
            "game/package.json",
        ):
            self.assertFalse(is_path_allowed(blocked, WRITE_SCOPE), blocked)
        for prefix in FORBIDDEN_PATHS:
            self.assertNotIn(prefix, WRITE_SCOPE)

    def test_static_violations_allows_custom_module_and_forbids_module_binding(self) -> None:
        files = [
            {
                "path": "game/src/main.js",
                "text": (
                    "import { createRuntime } from './platform/rule_runtime.mjs';\n"
                    "export { createRuntime };\n"
                    "const btn = typeof document !== 'undefined' && document.querySelector"
                    " ? document.querySelector('[data-testid=\"game-start\"]') : null;\n"
                    "const node = typeof document !== 'undefined' && document.querySelector"
                    " ? document.querySelector('[data-testid=\"game-state\"]') : null;\n"
                    "let won = false;\n"
                    "if (btn && node) btn.addEventListener('click', () => { won = true; node.dataset.gameState = won ? 'won' : 'playing'; });\n"
                ),
            },
            {
                "path": "game/index.html",
                "text": (
                    '<!doctype html><html><body>'
                    '<button data-testid="game-start" type="button">Start</button>'
                    '<output data-testid="game-state" data-game-state="playing"></output>'
                    '<script type="module" src="./src/main.js"></script>'
                    '</body></html>'
                ),
            },
            {"path": "game/src/modules/gdd-ship/ship_core.js", "text": "export const speed = 4;\n"},
            {"path": "game/tests/integration/runtime_integration.test.mjs", "text": "export const ok = true;\n"},
            {"path": "game/tests/integration/main_dom_smoke.test.mjs", "text": "export const ok = true;\n"},
        ]
        # No bundle/session passed (like total_verify), explicit empty system_declarations -> no xiyou trap!
        viols = static_violations(files, engine="html5-web", system_declarations=[])
        self.assertEqual(viols, [], viols)

        # module_binding.json under any module dir is still rejected.
        with_binding = files + [
            {"path": "game/src/modules/gdd-ship/module_binding.json", "text": "{}"}
        ]
        binding_viols = static_violations(with_binding, engine="html5-web", system_declarations=[])
        self.assertTrue(any("module_binding.json" in v and "禁写受管文件" in v for v in binding_viols), binding_viols)

        # Empty system_requirements in bundle never falls back to sys-001/sys-002.
        empty_bundle = NS(
            system_requirements=NS(stage_deliverables=[]),
            gdd_index=NS(modules=[NS(gdd_id="GDD-SHIP")]),
        )
        session = NS(tech_profile=NS(engine_plugin_id="html5-web"), tasks={}, state_events=None)
        viols_empty_bundle = static_violations(files, engine="html5-web", bundle=empty_bundle, session=session)
        self.assertEqual(viols_empty_bundle, [], viols_empty_bundle)

    def test_collect_reference_includes_arbitrary_module_dir_verbatim(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_ref_ship_") as tmp:
            repo = Path(tmp)
            ship_core = repo / "game/src/modules/gdd-ship/ship_core.js"
            ship_core.parent.mkdir(parents=True, exist_ok=True)
            ship_core.write_text("export const thrust = 9;\n", encoding="utf-8")
            binding = repo / "game/src/modules/gdd-ship/module_binding.json"
            binding.write_text('{"module": "gdd-ship"}', encoding="utf-8")
            ref = collect_reference(repo, "abc", engine="html5-web")
            by_path = {f["path"]: f for f in ref["files"]}
            self.assertTrue(by_path["game/src/modules/gdd-ship/ship_core.js"].get("write_domain"))
            self.assertNotIn("write_domain", by_path["game/src/modules/gdd-ship/module_binding.json"])


class TestTechScaffoldAuthoritativeReplay(unittest.TestCase):
    def test_render_scenario_replay_matches_template_verbatim(self) -> None:
        template_text = (ROOT / "se_contracts" / "templates" / "scenario_replay.mjs").read_text(encoding="utf-8")
        rendered = _render_scenario_replay_mjs()
        self.assertEqual(rendered, template_text)
        self.assertIn('from "./rule_runtime.mjs"', rendered)
        self.assertIn("scenarioTautologyReason", rendered)

    def test_scaffold_emits_authoritative_replay_without_rule_runtime(self) -> None:
        session = NS(
            project_id="ship-arena",
            spec_version="v1.0.0",
            tech_profile=NS(engine_plugin_id="html5-web"),
            state_events=NS(
                states=[NS(id="ST_HP", type="int", default=3)],
                events=[NS(id="EVT_HIT")],
                inputs=[NS(id="IN_DODGE")],
            ),
        )
        bundle = NS(
            manifest=NS(project_id="ship-arena", project_name="Ship Arena", spec_version="v1.0.0"),
            system_requirements=NS(stage_deliverables=[]),
        )
        ctx = {
            "writable_paths": ["game/"],
            "output_contract": {"engine_plugin_id": "html5-web", "required_files": []},
            "state_event_contract": {
                "states": [{"id": "ST_HP", "type": "int", "default": 3}],
                "events": [{"id": "EVT_HIT"}],
                "inputs": [{"id": "IN_DODGE"}],
            },
        }
        res = build_deterministic_web_tech_scaffold(session, bundle, ctx)
        by_path = {f["path"]: f["content"] for f in res["files"]}
        self.assertNotIn("game/tools/rule_runtime.mjs", by_path)
        self.assertIn("game/tools/scenario_replay.mjs", by_path)
        template_norm = (ROOT / "se_contracts" / "templates" / "scenario_replay.mjs").read_text(encoding="utf-8").replace("\r\n", "\n")
        self.assertEqual(by_path["game/tools/scenario_replay.mjs"], template_norm)


@unittest.skipUnless(NODE, "需要 Node.js")
class TestRuleRuntimeStringDeltaFix(unittest.TestCase):
    def test_non_numeric_prefixed_strings_assigned_literally(self) -> None:
        rule_uri = RULE_RUNTIME_TEMPLATE.as_uri()
        out = _run_node(
            f"""
import assert from "node:assert/strict";
import {{ createRuntime }} from {json.dumps(rule_uri)};

const spec = {{
  initial_state: {{ dir: "idle", token: "ok", hp: 5, score: 1.5 }},
  transitions: [
    {{
      on_input: "IN_LEFT",
      set_state: {{
        dir: "-left",
        token: "--",
        noneVal: "-none",
        plusWord: "+bonus",
        dashOnly: "-",
        hp: "-2",
        score: "+0.5",
      }},
      clamp: {{ hp: [0, 10] }},
    }},
  ],
}};
const rt = createRuntime(spec);
const res = rt.step(rt.init(), {{ input: "IN_LEFT" }}, 0);
assert.equal(res.state.dir, "-left");
assert.equal(res.state.token, "--");
assert.equal(res.state.noneVal, "-none");
assert.equal(res.state.plusWord, "+bonus");
assert.equal(res.state.dashOnly, "-");
assert.equal(res.state.hp, 3);
assert.equal(res.state.score, 2.0);
console.log(JSON.stringify(res.state));
"""
        )
        self.assertEqual(out["dir"], "-left")
        self.assertEqual(out["hp"], 3)
        self.assertEqual(out["score"], 2.0)


@unittest.skipUnless(NODE, "需要 Node.js")
class TestHtml5MediaRuntimeEnhancements(unittest.TestCase):
    def test_audio_preload_before_audio_context_and_telemetry(self) -> None:
        media_uri = HTML5_MEDIA_RUNTIME_TEMPLATE.as_uri()
        out = _run_node(
            f"""
import assert from "node:assert/strict";
import {{ createMediaAssetBank, createPlayableGameHost }} from {json.dumps(media_uri)};

let ctxCreated = 0;
let fetchedUrls = [];
let decodeCalls = 0;

const bank = createMediaAssetBank({{
  fetchFn: async (url) => {{
    fetchedUrls.push(url);
    return {{
      ok: true,
      async arrayBuffer() {{
        return new Uint8Array([82, 73, 70, 70, 0, 0, 0, 0]).buffer;
      }},
      async json() {{ return {{}}; }},
    }};
  }},
  audioContextFactory: () => {{
    ctxCreated += 1;
    return {{
      state: "running",
      destination: {{}},
      async decodeAudioData(buf) {{
        decodeCalls += 1;
        return {{ duration: 0.1, byteLength: buf.byteLength }};
      }},
    }};
  }},
  audioIndex: {{
    assets: [
      {{ asset_id: "AUD-1", file: "game/assets/audio/hit.wav" }},
      {{ asset_id: "AUD-2", file: "assets/audio/bg.wav" }},
    ],
  }},
}});

// Before unlockAudio, loadAll() MUST still fetch audio arrayBuffers and report registered/loaded counts!
const statsBefore = await bank.loadAll({{}});
assert.equal(statsBefore.audio.registeredCount, 2);
assert.equal(statsBefore.audio.loadedCount, 2);
assert.equal(fetchedUrls.length, 2);

const win = {{}};
const host = createPlayableGameHost({{ mediaBank: bank, win }});
assert.equal(win.__SE_RUNTIME_TELEMETRY__.audioRegisteredCount, 2);
assert.equal(win.__SE_RUNTIME_TELEMETRY__.audioLoadedCount, 2);

// Once unlockAudio runs, pre-fetched buffers are decoded without refetching.
bank.unlockAudio();
await new Promise((r) => setTimeout(r, 20));
assert.ok(ctxCreated >= 1);
assert.equal(decodeCalls, 2);
assert.equal(fetchedUrls.length, 2);
assert.equal(host.getTelemetry().audioDecodedCount, 2);

console.log(JSON.stringify(host.getTelemetry()));
"""
        )
        self.assertEqual(out["audioRegisteredCount"], 2)
        self.assertEqual(out["audioLoadedCount"], 2)
        self.assertEqual(out["audioDecodedCount"], 2)

    def test_derive_active_game_state_aliases_and_custom_mapper(self) -> None:
        media_uri = HTML5_MEDIA_RUNTIME_TEMPLATE.as_uri()
        out = _run_node(
            f"""
import assert from "node:assert/strict";
import {{ createPlayableGameHost }} from {json.dumps(media_uri)};

const check = (initialState, expected, deriveGameState = undefined) => {{
  const host = createPlayableGameHost({{ initialState, deriveGameState }});
  assert.equal(host.getTelemetry().activeGameState, expected, JSON.stringify(initialState));
}};

// Priority: explicit se_state/ST_GAME_STATE/gameState beats phase/status
check({{ ST_GAME_STATE: "playing", ST_PHASE: "VICTORY" }}, "playing");
// Alias mapping across ST_PHASE / ST_STATUS / phase / status
check({{ ST_PHASE: "VICTORY" }}, "won");
check({{ ST_STATUS: "CLEARED" }}, "won");
check({{ phase: "GAME_OVER" }}, "lost");
check({{ status: "DEFEAT" }}, "lost");
check({{ phase: "ACTIVE" }}, "playing");
check({{ status: "IN_GAME" }}, "playing");
check({{ ST_PHASE: "PAUSE" }}, "paused");
check({{ ST_STATUS: "TITLE" }}, "ready");
check({{ ST_PHASE: "MENU" }}, "ready");
check({{ ST_PHASE: "IDLE" }}, "ready");
// Direct enum alias on ST_GAME_STATE
check({{ ST_GAME_STATE: "WIN" }}, "won");
check({{ gameState: "FAILED" }}, "lost");
// Custom mapper hook
check({{ customFlag: "done" }}, "won", (s) => (s.customFlag === "done" ? "VICTORY" : "ready"));
// runEnded / runPaused / runActive still beat ST_PHASE fallback
check({{ runEnded: true, runWon: false, ST_PHASE: "ACTIVE" }}, "lost");
check({{ runActive: true, ST_PHASE: "IDLE" }}, "playing");

console.log(JSON.stringify({{ ok: true }}));
"""
        )
        self.assertTrue(out["ok"])


class TestHtmlReleaseEntryFixes(unittest.TestCase):
    def test_hud_selectors_include_generic_selectors(self) -> None:
        for sel in ("[data-hud]", "#hud", ".hud", '[role="status"]'):
            self.assertIn(sel, _HUD_SELECTORS)

    def test_devtools_active_port_empty_file_race(self) -> None:
        reads = {"count": 0}
        orig_read_text = Path.read_text
        orig_is_file = Path.is_file

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps([{"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/page"}]).encode()

        class _FakeOpener:
            def open(self, url, timeout=3):
                return _FakeResp()

        class _FakeConn:
            def __init__(self):
                self._ids = []

            def settimeout(self, _):
                pass

            def send(self, payload):
                msg = json.loads(payload)
                self._ids.append(msg["id"])

            def recv(self):
                return json.dumps({"id": self._ids.pop(0), "result": {}})

            def close(self):
                pass

        class _FakeBrowser:
            pid = 12345

            def poll(self):
                return None

            def wait(self, timeout=5):
                return 0

        def fake_is_file(self_path: Path):
            if self_path.name == "DevToolsActivePort":
                return True
            return orig_is_file(self_path)

        def fake_read_text(self_path: Path, *args, **kwargs):
            if self_path.name == "DevToolsActivePort":
                reads["count"] += 1
                # First two reads see an empty file while Chromium is flushing it!
                return "" if reads["count"] <= 2 else "9222\n/devtools/browser/abc\n"
            return orig_read_text(self_path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch("execution_plane.html_release_entry._browser_executable", return_value="fake-edge"),
                patch("execution_plane.html_release_entry.subprocess.Popen", return_value=_FakeBrowser()),
                patch("execution_plane.html_release_entry.build_opener", return_value=_FakeOpener()),
                patch("websocket.create_connection", return_value=_FakeConn()),
                patch.object(Path, "is_file", fake_is_file),
                patch.object(Path, "read_text", fake_read_text),
            ):
                with _open_html_session(root, None, timeout_sec=5.0) as (page, _origin):
                    self.assertIsNotNone(page)
        self.assertGreaterEqual(reads["count"], 3)

    def test_keyboard_game_and_prefetched_audio_pass_playability_gate(self) -> None:
        browser = _find_browser()
        if not browser:
            self.skipTest("当前主机未安装 Chromium/Edge")

        index_html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    body { margin: 0; background: #0f172a; color: #f8fafc; font-family: sans-serif; }
    #game-canvas { display: block; width: 320px; height: 180px; }
  </style>
</head>
<body>
  <button data-testid="game-start" type="button">开始</button>
  <button id="btn-mute" data-input-id="IN_MUTE" type="button">静音</button>
  <div class="hud" role="status">Score: 0</div>
  <output data-testid="game-state" data-game-state="playing">playing</output>
  <canvas id="game-canvas" width="320" height="180"></canvas>
  <script>
    const telemetry = window.__SE_RUNTIME_TELEMETRY__ = {
      loadedSvgCount: 0,
      renderedSvgCount: 0,
      audioRegisteredCount: 1,
      audioLoadedCount: 0,
      audioDecodedCount: 0,
      audioPlayedCount: 0,
    };
    const canvas = document.getElementById('game-canvas');
    const ctx = canvas.getContext('2d');
    const hud = document.querySelector('.hud');
    const img = new Image();
    img.onload = () => { telemetry.loadedSvgCount = 1; draw(20); };
    img.src = './assets/art/ship.svg';
    fetch('./assets/audio/hit.wav').then((r) => r.arrayBuffer()).then(() => {
      telemetry.audioLoadedCount = 1;
    });
    let x = 20;
    let score = 0;
    function draw(px) {
      ctx.fillStyle = '#0f172a';
      ctx.fillRect(0, 0, 320, 180);
      if (img.complete && img.naturalWidth > 0) {
        ctx.drawImage(img, px, 60, 32, 32);
        telemetry.renderedSvgCount += 1;
      }
    }
    // Only responds to ArrowRight / Space, NOT start or canvas click!
    window.addEventListener('keydown', (e) => {
      if (e.code === 'ArrowRight' || e.code === 'Space') {
        score += 10;
        x += 30;
        hud.textContent = 'Score: ' + score;
        draw(x);
      }
    });
    draw(x);
  </script>
</body>
</html>
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            (game / "assets" / "art").mkdir(parents=True)
            (game / "assets" / "audio").mkdir(parents=True)
            (game / "index.html").write_text(index_html, encoding="utf-8")
            (game / "assets" / "art" / "ship.svg").write_text(_minimal_svg(), encoding="utf-8")
            (game / "assets" / "audio" / "hit.wav").write_bytes(_minimal_wav_bytes())

            report = probe_html_playability(root, browser_executable=browser, wait_after_input_ms=300)
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["checks"]["audio_assets_wired"], report)
            self.assertTrue(report["checks"]["hud_or_state_changed"], report)
            self.assertIn("ArrowRight", report["details"]["extra_inputs_probed"]["pressed_keys"])
            # Mute button must NOT be clicked by fallback probe!
            self.assertNotIn("IN_MUTE", report["details"]["extra_inputs_probed"]["clicked_buttons"])


class TestAssetSynthCollisionFix(unittest.TestCase):
    def test_auto_bound_missing_events_never_overwrite_existing_wav(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_synth_col_") as tmp:
            workdir = Path(tmp)
            idx_rel = "game/assets/audio/index.yaml"
            idx_path = workdir / idx_rel
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            # Item 1 explicitly uses aud_001_02.wav, so len(normalized_items)+1 == 2 would collide!
            idx_data = {
                "items": [
                    {
                        "asset_id": "AUD-001-S02",
                        "file": "game/assets/audio/aud_001_02.wav",
                        "kind": "sfx",
                        "duration_sec": 0.5,
                        "binds": {"event_trigger": {"event_id": "EVT_ONE"}},
                    }
                ]
            }
            idx_path.write_text(yaml.safe_dump(idx_data, sort_keys=False), encoding="utf-8")
            manifest = ArtifactManifest(
                task_id="AUD-001",
                attempt=1,
                files=[ArtifactFile(path=idx_rel, sha256="0" * 64)],
                summary="synth collision test",
            )
            ctx = {
                "writable_paths": ["game/assets/audio/"],
                "requirement": {
                    "req_id": "AUD-001",
                    "trigger_event_ids": ["EVT_ONE", "EVT_TWO", "EVT_THREE"],
                },
            }
            out_manifest = asset_synth.materialize_assets(
                kind="AUD", workdir=workdir, manifest=manifest, ctx=ctx
            )
            written_idx = yaml.safe_load(idx_path.read_text(encoding="utf-8"))
            files = [it["file"] for it in written_idx["items"]]
            self.assertEqual(len(files), 3)
            self.assertEqual(len(files), len(set(files)), f"filename collision detected: {files}")
            for rel in files:
                self.assertTrue((workdir / rel).is_file(), rel)
            self.assertEqual(
                {it["binds"]["event_trigger"]["event_id"] for it in written_idx["items"]},
                {"EVT_ONE", "EVT_TWO", "EVT_THREE"},
            )
            manifest_paths = {f.path for f in out_manifest.files}
            self.assertTrue(set(files) <= manifest_paths)

    def test_auto_bound_missing_events_rejects_disallowed_scope(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_synth_scope_") as tmp:
            workdir = Path(tmp)
            idx_rel = "game/assets/audio/index.yaml"
            idx_path = workdir / idx_rel
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            idx_data = {
                "items": [
                    {
                        "asset_id": "AUD-001-S01",
                        "file": "game/assets/audio/aud_001_01.wav",
                        "kind": "sfx",
                        "duration_sec": 0.5,
                        "binds": {"event_trigger": {"event_id": "EVT_ONE"}},
                    }
                ]
            }
            idx_path.write_text(yaml.safe_dump(idx_data, sort_keys=False), encoding="utf-8")
            manifest = ArtifactManifest(
                task_id="AUD-001",
                attempt=1,
                files=[ArtifactFile(path=idx_rel, sha256="0" * 64)],
                summary="synth scope test",
            )
            # Only allow index.yaml + aud_001_01.wav, disallow aud_001_02.wav auto-creation
            ctx = {
                "writable_paths": [idx_rel, "game/assets/audio/aud_001_01.wav"],
                "requirement": {
                    "req_id": "AUD-001",
                    "trigger_event_ids": ["EVT_ONE", "EVT_TWO"],
                },
            }
            with self.assertRaises(OrchestratorError) as err:
                asset_synth.materialize_assets(
                    kind="AUD", workdir=workdir, manifest=manifest, ctx=ctx
                )
            self.assertEqual(err.exception.code, "ERR_ASSET_SYNTH")


if __name__ == "__main__":
    unittest.main()

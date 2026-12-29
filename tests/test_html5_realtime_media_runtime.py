"""Tests for Track 3: real-time dt ticks in rule_runtime.mjs, html5_media_runtime.mjs,
and HTML5 platform provisioning / prompt updates in integ_runtime.py & _service_prompts.py.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from execution_plane._service_prompts import BOOTSTRAP_TECH_PRODUCE_RULES
from execution_plane.integ_runtime import (
    HTML5_MEDIA_RUNTIME_TEMPLATE,
    PLATFORM_HTML5_MEDIA_RUNTIME_REL,
    PLATFORM_RULE_RUNTIME_REL,
    PRODUCE_RULES,
    RULE_RUNTIME_TEMPLATE,
    produce_rules_for,
    provision_html5_platform_runtime,
)

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""


def _run_node(script: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="se_rt_media_") as tmp:
        path = Path(tmp) / "check.mjs"
        path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [NODE, str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"node failed (exit={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "需要 Node.js 执行 ES module 运行时测试")
class TestRuleRuntimeRealtimeTick(unittest.TestCase):
    def test_tick_rules_countdown_wrap_and_post_threshold(self) -> None:
        rule_uri = RULE_RUNTIME_TEMPLATE.as_uri()
        out = _run_node(
            f"""
import assert from "node:assert/strict";
import {{ createRuntime }} from {json.dumps(rule_uri)};

const spec = {{
  eval_mode: "staged",
  initial_state: {{
    runActive: true,
    runPaused: false,
    runEnded: false,
    ST_GAME_STATE: "playing",
    ST_RUN_TIME: 60,
    ST_BEAT_PHASE: 0,
  }},
  tick_rules: [
    {{
      when_state: {{ runActive: true, runPaused: false, runEnded: false }},
      delta_per_sec: {{ ST_RUN_TIME: -1, ST_BEAT_PHASE: 2.0 }},
      clamp: {{ ST_RUN_TIME: [0, 60] }},
      wrap: {{ ST_BEAT_PHASE: [0, 1] }},
      emit_on_wrap: ["EVT_BEAT"],
    }},
  ],
  transitions: [
    {{
      phase: "post",
      when_state: {{ ST_RUN_TIME: {{ lte: 0 }}, runEnded: false }},
      set_state: {{ runEnded: true, runActive: false, ST_GAME_STATE: "won" }},
      emit_events: ["EVT_RUN_END"],
    }},
  ],
}};

const rt = createRuntime(spec);
let state = rt.init();

// dtMs = 0 不改变时间与相位，也不产生 tick 事件
const zeroOut = rt.stepFrame(state, [], 0);
assert.equal(zeroOut.state.ST_RUN_TIME, 60);
assert.equal(zeroOut.state.ST_BEAT_PHASE, 0);
assert.deepEqual(zeroOut.emitted, []);

// 500ms: ST_RUN_TIME 60 -> 59.5, ST_BEAT_PHASE 0 -> 1.0 缠绕归 0 并触发 EVT_BEAT
const halfOut = rt.stepFrame(zeroOut.state, [], 500);
assert.equal(halfOut.state.ST_RUN_TIME, 59.5);
assert.equal(halfOut.state.ST_BEAT_PHASE, 0);
assert.deepEqual(halfOut.emitted, ["EVT_BEAT"]);

// 再过 500ms: ST_RUN_TIME 59.5 -> 59, 再触发 EVT_BEAT
const oneSecOut = rt.tick(halfOut.state, 500);
assert.equal(oneSecOut.state.ST_RUN_TIME, 59);
assert.equal(oneSecOut.state.ST_BEAT_PHASE, 0);
assert.deepEqual(oneSecOut.emitted, ["EVT_BEAT"]);

// 60000ms: 钳位到 0 并立即通过 post 规则触发 EVT_RUN_END
const endOut = rt.stepFrame(oneSecOut.state, [], 60000);
assert.equal(endOut.state.ST_RUN_TIME, 0);
assert.equal(endOut.state.runEnded, true);
assert.equal(endOut.state.ST_GAME_STATE, "won");
assert.ok(endOut.emitted.includes("EVT_RUN_END"));

// 暂停态不再扣减时间
const paused = rt.init({{ runPaused: true, ST_RUN_TIME: 10 }});
const pausedOut = rt.stepFrame(paused, [], 1000);
assert.equal(pausedOut.state.ST_RUN_TIME, 10);
assert.deepEqual(pausedOut.emitted, []);

console.log(JSON.stringify({{
  halfTime: halfOut.state.ST_RUN_TIME,
  oneSecTime: oneSecOut.state.ST_RUN_TIME,
  endState: endOut.state.ST_GAME_STATE,
  endEvents: endOut.emitted,
}}));
"""
        )
        self.assertEqual(out["halfTime"], 59.5)
        self.assertEqual(out["oneSecTime"], 59)
        self.assertEqual(out["endState"], "won")
        self.assertIn("EVT_RUN_END", out["endEvents"])

    def test_on_tick_transition_rule_support(self) -> None:
        rule_uri = RULE_RUNTIME_TEMPLATE.as_uri()
        out = _run_node(
            f"""
import assert from "node:assert/strict";
import {{ createRuntime }} from {json.dumps(rule_uri)};

const spec = {{
  initial_state: {{ ST_TIMER: 5, ST_DONE: false }},
  transitions: [
    {{
      on_tick: true,
      when_state: {{ ST_DONE: false }},
      delta_per_sec: {{ ST_TIMER: -1 }},
      clamp: {{ ST_TIMER: [0, 5] }},
    }},
    {{
      when_state: {{ ST_TIMER: {{ lte: 0 }}, ST_DONE: false }},
      set_state: {{ ST_DONE: true }},
      emit_events: ["EVT_TIMEOUT"],
    }},
  ],
}};

const rt = createRuntime(spec);
let state = rt.init();

// 离线 step 不应执行 on_tick 规则
const actOut = rt.step(state, {{ input: "IN_NOOP" }}, 0);
assert.equal(actOut.state.ST_TIMER, 5);

const t1 = rt.tick(state, 1000);
assert.equal(t1.state.ST_TIMER, 4);
assert.deepEqual(t1.emitted, []);

const t2 = rt.tick(t1.state, 5000);
assert.equal(t2.state.ST_TIMER, 0);
assert.equal(t2.state.ST_DONE, true);
assert.deepEqual(t2.emitted, ["EVT_TIMEOUT"]);

console.log(JSON.stringify({{ timer: t2.state.ST_TIMER, emitted: t2.emitted }}));
"""
        )
        self.assertEqual(out["timer"], 0)
        self.assertEqual(out["emitted"], ["EVT_TIMEOUT"])

    def test_live_single_mode_prevents_contradictory_double_fire(self) -> None:
        rule_uri = RULE_RUNTIME_TEMPLATE.as_uri()
        out = _run_node(
            f"""
import assert from "node:assert/strict";
import {{ createRuntime }} from {json.dumps(rule_uri)};

const spec = {{
  initial_state: {{ hits: 0, misses: 0, combo: 0, clicks: 0 }},
  transitions: [
    {{
      on_input: "IN_HAMMER",
      mode: "on_beat",
      set_state: {{ hits: "+1" }},
      emit_events: ["EVT_HIT"],
    }},
    {{
      on_input: "IN_HAMMER",
      mode: "on_beat",
      set_state: {{ combo: "+1" }},
    }},
    {{
      on_input: "IN_HAMMER",
      mode: "off_beat",
      set_state: {{ misses: "+1" }},
      emit_events: ["EVT_MISS"],
    }},
    {{
      on_input: "IN_HAMMER",
      set_state: {{ clicks: "+1" }},
    }},
  ],
}};

// 默认关闭 live_single_mode：同 on_input 同时存在无 mode 默认规则与具名 mode 分支时，
// 无 action.mode 仅执行无 mode 默认规则，不再误触发互斥的 on_beat / off_beat 分支。
const legacy = createRuntime(spec);
const legacyOut = legacy.step(legacy.init(), {{ input: "IN_HAMMER" }}, 0);
assert.equal(legacyOut.state.hits, 0);
assert.equal(legacyOut.state.misses, 0);
assert.equal(legacyOut.state.clicks, 1);
assert.deepEqual(legacyOut.emitted, []);

// 开启 live_single_mode：mode 缺失的单次实时点击仅执行首个匹配 mode 分组
const live = createRuntime(spec, {{ live_single_mode: true }});
const liveOut = live.step(live.init(), {{ input: "IN_HAMMER" }}, 0);
assert.equal(liveOut.state.hits, 1);
assert.equal(liveOut.state.combo, 1);
assert.equal(liveOut.state.misses, 0);
assert.equal(liveOut.state.clicks, 1);
assert.deepEqual(liveOut.emitted, ["EVT_HIT"]);

// 显式指定 mode 仍精准命中对应分支
const explicitMiss = live.step(live.init(), {{ input: "IN_HAMMER", mode: "off_beat" }}, 0);
assert.equal(explicitMiss.state.hits, 0);
assert.equal(explicitMiss.state.misses, 1);
assert.deepEqual(explicitMiss.emitted, ["EVT_MISS"]);

console.log(JSON.stringify({{
  legacyEmitted: legacyOut.emitted,
  liveEmitted: liveOut.emitted,
  explicitMissEmitted: explicitMiss.emitted,
}}));
"""
        )
        self.assertEqual(out["legacyEmitted"], [])
        self.assertEqual(out["liveEmitted"], ["EVT_HIT"])
        self.assertEqual(out["explicitMissEmitted"], ["EVT_MISS"])


@unittest.skipUnless(NODE, "需要 Node.js 执行 ES module 运行时测试")
class TestHtml5MediaRuntime(unittest.TestCase):
    def test_media_runtime_assets_canon_routing_dom_and_telemetry(self) -> None:
        media_uri = HTML5_MEDIA_RUNTIME_TEMPLATE.as_uri()
        out = _run_node(
            f"""
import assert from "node:assert/strict";
import {{
  resolveGameAssetPath,
  createMediaAssetBank,
  createPlayableGameHost,
}} from {json.dumps(media_uri)};

// 1. 路径归一化与安全拒绝
assert.equal(resolveGameAssetPath("game/assets/art/hero.svg"), "./assets/art/hero.svg");
assert.equal(resolveGameAssetPath("./game/assets/audio/hit.wav"), "./assets/audio/hit.wav");
assert.equal(resolveGameAssetPath("assets/art/bg.svg"), "./assets/art/bg.svg");
assert.equal(resolveGameAssetPath("../secret.svg"), "");
assert.equal(resolveGameAssetPath("C:\\\\Windows\\\\a.svg"), "");
assert.equal(resolveGameAssetPath("https://evil.example/a.svg"), "");
assert.equal(resolveGameAssetPath("/abs/path.svg"), "");

// 2. 模拟 Image / AudioContext / fetch / Canvas2D / DOM
const createdImages = [];
const drawImageCalls = [];
let decodeCalls = 0;
let bufferStartCalls = 0;
let resumeCalls = 0;

class MockImage {{
  constructor() {{
    this.decoding = "";
    this.complete = false;
    this.naturalWidth = 0;
    this.onload = null;
    this.onerror = null;
    this._src = "";
    createdImages.push(this);
  }}
  set src(val) {{
    this._src = val;
    this.complete = true;
    this.naturalWidth = 128;
    if (this.onload) this.onload();
  }}
  get src() {{
    return this._src;
  }}
}}

class MockAudioContext {{
  constructor() {{
    this.state = "suspended";
    this.destination = {{}};
  }}
  async resume() {{
    resumeCalls += 1;
    this.state = "running";
  }}
  async decodeAudioData(buf) {{
    decodeCalls += 1;
    return {{ duration: 0.2, byteLength: buf.byteLength }};
  }}
  createBufferSource() {{
    return {{
      buffer: null,
      loop: false,
      playbackRate: {{ value: 1 }},
      connect() {{}},
      start() {{ bufferStartCalls += 1; }},
      stop() {{}},
    }};
  }}
  createGain() {{
    return {{
      gain: {{ value: 1 }},
      connect() {{}},
    }};
  }}
}}

const fakeFetch = async (url) => ({{
  ok: true,
  async arrayBuffer() {{
    return new Uint8Array([82, 73, 70, 70, 0, 0, 0, 0]).buffer;
  }},
  async json() {{
    return {{}};
  }},
}});

const artIndex = {{
  assets: [
    {{ asset_id: "ART-BG", req_id: "ART-001", role: "background", file: "game/assets/art/bg.svg", format: "svg" }},
    {{ asset_id: "ART-HERO", req_id: "ART-002", role: "character", tag: "hammer", file: "assets/art/hero.svg", format: "svg" }},
  ],
}};
const audioIndex = {{
  assets: [
    {{ asset_id: "AUD-HIT", req_id: "AUD-001", role: "sfx", file: "game/assets/audio/hit.wav", binds: {{ event_trigger: {{ event_id: "EVT_HIT" }} }} }},
  ],
}};

const bank = createMediaAssetBank({{
  fetchFn: fakeFetch,
  imageFactory: () => new MockImage(),
  audioContextFactory: () => new MockAudioContext(),
  artIndex,
  audioIndex,
}});

assert.equal(bank.artState.loaded, 2);
assert.equal(bank.artState.total, 2);
assert.ok(bank.getImage("ART-HERO"));
assert.ok(bank.getImage("hero.svg"));
assert.ok(bank.getImage("background"));

// 3. 模拟 Canvas2D 与 DOM
const canvas = {{
  width: 800,
  height: 450,
  getContext() {{
    return {{
      fillStyle: "",
      font: "",
      clearRect() {{}},
      fillRect() {{}},
      fillText() {{}},
      save() {{}},
      restore() {{}},
      translate() {{}},
      drawImage(...args) {{ drawImageCalls.push(args); }},
    }};
  }},
}};

const makeEl = () => ({{
  textContent: "",
  dataset: {{}},
  attrs: {{}},
  setAttribute(k, v) {{ this.attrs[k] = v; }},
  getAttribute(k) {{ return this.attrs[k]; }},
}});
const els = {{
  '[data-testid="game-state"]': makeEl(),
  '[data-testid="game-phase"]': makeEl(),
  '#hud-time': makeEl(),
  '#hud-coin': makeEl(),
  '#hud-combo-mult': makeEl(),
}};
const coinBindingEl = makeEl();
coinBindingEl.setAttribute("data-state-id", "ST_COINS");

const doc = {{
  querySelector(sel) {{ return els[sel] || null; }},
  querySelectorAll(sel) {{ return sel === "[data-state-id]" ? [coinBindingEl] : []; }},
}};
const win = {{}};

const systemSpec = {{
  req_id: "SYS-001",
  eval_mode: "staged",
  inputs: ["IN_IN_HAMMER"],
  initial_state: {{
    ST_GAME_STATE: "playing",
    se_phase: "shift-1",
    ST_RUN_TIME: 60,
    ST_COINS: 0,
    ST_COMBO_MULT: 1,
    ST_BEAT_PHASE: 0,
    runActive: true,
    runPaused: false,
    runEnded: false,
  }},
  tick_rules: [
    {{
      when_state: {{ runActive: true, runPaused: false, runEnded: false }},
      delta_per_sec: {{ ST_RUN_TIME: -1, ST_BEAT_PHASE: 2 }},
      clamp: {{ ST_RUN_TIME: [0, 60] }},
      wrap: {{ ST_BEAT_PHASE: [0, 1] }},
      emit_on_wrap: ["EVT_BEAT"],
    }},
  ],
  transitions: [
    {{
      on_input: "IN_IN_HAMMER",
      mode: "on_beat",
      set_state: {{ ST_COINS: "+10" }},
      emit_events: ["EVT_HIT"],
    }},
    {{
      on_input: "IN_IN_HAMMER",
      mode: "off_beat",
      emit_events: ["EVT_MISS"],
    }},
    {{
      phase: "post",
      when_state: {{ ST_RUN_TIME: {{ lte: 0 }}, runEnded: false }},
      set_state: {{ runEnded: true, runActive: false, ST_GAME_STATE: "won" }},
      emit_events: ["EVT_RUN_END"],
    }},
  ],
}};

const generated = {{
  art: artIndex,
  audio: audioIndex,
  narrative: {{
    assets: [
      {{ line_id: "L_HIT", text: "打铁成功!", when: {{ event_trigger: {{ event_id: "EVT_HIT" }} }} }},
    ],
  }},
}};

const host = createPlayableGameHost({{
  systems: [systemSpec],
  generated,
  canvas,
  doc,
  win,
  mediaBank: bank,
}});

// IN_HAMMER 应归一化匹配 IN_IN_HAMMER，单次实时点击仅触发 on_beat，不双触发 off_beat
const res = host.dispatchInput("IN_HAMMER");
assert.equal(res.state.ST_COINS, 10);
assert.equal(res.emitted.includes("EVT_HIT"), true);
assert.equal(res.emitted.includes("EVT_MISS"), false);

// 等微任务完成 WAV 解码与 BufferSource.start()
await new Promise((r) => setTimeout(r, 20));
assert.ok(decodeCalls >= 1);
assert.ok(bufferStartCalls >= 1);
assert.ok(resumeCalls >= 1);

// tick 推进时间并重绘 SVG
host.tick(1000);
assert.equal(host.getState().ST_RUN_TIME, 59);
assert.equal(els['#hud-time'].textContent, "59");
assert.equal(els['#hud-coin'].textContent, "10");
assert.equal(els['[data-testid="game-state"]'].getAttribute("data-game-state"), "playing");
assert.equal(coinBindingEl.textContent, "10");
assert.ok(drawImageCalls.length >= 2);

const tel = win.__SE_RUNTIME_TELEMETRY__;
assert.ok(tel.frameCount >= 1);
assert.equal(tel.inputCount, 1);
assert.ok(tel.stateUpdates >= 2);
assert.equal(tel.loadedSvgCount, 2);
assert.ok(tel.renderedSvgCount >= 2);
assert.equal(tel.audioDecodedCount, 1);
assert.equal(tel.audioPlayedCount, 1);
assert.equal(tel.activeGameState, "playing");

// 时间归零 -> 权威状态与 DOM 同步到 won
host.tick(60000);
assert.equal(host.getState().ST_GAME_STATE, "won");
assert.equal(els['[data-testid="game-state"]'].getAttribute("data-game-state"), "won");
assert.equal(win.__SE_RUNTIME_TELEMETRY__.activeGameState, "won");

console.log(JSON.stringify({{
  coins: host.getState().ST_COINS,
  time: host.getState().ST_RUN_TIME,
  drawImageCalls: drawImageCalls.length,
  telemetry: win.__SE_RUNTIME_TELEMETRY__,
}}));
"""
        )
        self.assertEqual(out["coins"], 10)
        self.assertEqual(out["time"], 0)
        self.assertGreaterEqual(out["drawImageCalls"], 2)
        self.assertEqual(out["telemetry"]["audioDecodedCount"], 1)
        self.assertEqual(out["telemetry"]["audioPlayedCount"], 1)
        self.assertEqual(out["telemetry"]["activeGameState"], "won")


class TestIntegRuntimeProvisioningAndPrompts(unittest.TestCase):
    def test_provision_html5_platform_runtime_writes_both_templates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_provision_") as tmp:
            ws = Path(tmp)
            written = provision_html5_platform_runtime(ws)
            self.assertEqual(
                written,
                [PLATFORM_RULE_RUNTIME_REL, PLATFORM_HTML5_MEDIA_RUNTIME_REL],
            )
            for rel in written:
                target = ws / rel
                self.assertTrue(target.is_file(), rel)
                self.assertGreater(target.stat().st_size, 500, rel)
            self.assertEqual(
                (ws / PLATFORM_RULE_RUNTIME_REL).read_text(encoding="utf-8"),
                RULE_RUNTIME_TEMPLATE.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                (ws / PLATFORM_HTML5_MEDIA_RUNTIME_REL).read_text(encoding="utf-8"),
                HTML5_MEDIA_RUNTIME_TEMPLATE.read_text(encoding="utf-8"),
            )

    def test_prompts_require_single_source_canon_input_real_media_and_raf(self) -> None:
        html_rules = produce_rules_for(
            {
                "engine_family": "html5-web",
                "system_req_ids": [],
                "event_ids": [],
                "write_scope": ["game/src/main.js"],
                "required_files": ["game/src/main.js"],
            }
        )
        for text in (PRODUCE_RULES, html_rules):
            for needle in (
                "html5_media_runtime.mjs",
                "createMediaAssetBank",
                "createPlayableGameHost",
                "canonInput",
                "Image/drawImage",
                "AudioContext",
                "canvas.dataset.activeArt",
                "canvas.dataset.activeAudio",
                "requestAnimationFrame",
                "RuntimeKernel",
            ):
                self.assertIn(needle, text, needle)

        for needle in (
            "min-height: 100vh",
            "overflow-y: auto",
            "html5_media_runtime.mjs",
            "RuntimeKernel",
        ):
            self.assertIn(needle, BOOTSTRAP_TECH_PRODUCE_RULES, needle)


if __name__ == "__main__":
    unittest.main()

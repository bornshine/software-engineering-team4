"""Item 46 Phase 3A 定向回归测试：语义色块视觉探针、VISUAL-POLISH 零逻辑回归
原子回滚闭环、QA-FINAL 受控挂载、Godot 4 离屏 GL Compatibility 关键帧截屏与
visual_craft 视觉槽位路由。

所有 LLM/VLM 探测均使用本地回环 mock HTTP；Godot 测试在临时极简工程上调用
本机 Godot 4（不可用时诚实 skip / 返回 captured=False），零外部付费 API。
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import model_library
from execution_plane import total_merger as _tm_mod
from execution_plane.ai import Roster
from execution_plane.godot_release_entry import (
    _find_godot_capture_executable,
    build_godot_visual_capture_command,
    capture_godot_visual_frames,
)
from execution_plane.total_merger import TotalMerger
from execution_plane.visual_polish import (
    build_visual_polish_prompt,
    run_visual_polish_loop,
    validate_visual_polish_write_scope,
    visual_polish_v1_enabled,
)
from model_library import (
    ModelLibraryStore,
    PoolModeError,
    resolve_visual_polish_model,
    validate_visual_craft_override,
)
from se_contracts import limits
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    SessionState,
    TechProfile,
)
from se_contracts.visual_checks import (
    decode_png_rgba,
    encode_png_rgba,
    evaluate_visual_l1_checks,
)
from se_contracts.visual_contract import compile_visual_style_contract
from se_contracts.visual_review import VISUAL_RUBRIC_DIMENSIONS
from se_llm.http_client import (
    get_cached_vision_capability,
    is_vision_marked_unsupported,
    probe_vision_capability,
    reset_endpoint_param_caps,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_HANDOFF = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _MockVisionServer:
    def __init__(self, responder) -> None:
        self.responder = responder
        self.requests: List[Dict[str, Any]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {}
                rec = {"path": self.path, "headers": dict(self.headers), "body": body}
                outer.requests.append(rec)
                status, payload = outer.responder(rec)
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(int(status))
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockVisionServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class SemanticVisionProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_probe_sends_16x16_green_png_and_accepts_correct_answer(self) -> None:
        for answer in ("GREEN", '{"color": "green"}'):
            reset_endpoint_param_caps()

            def _ok(_rec, _answer=answer):
                return 200, {
                    "choices": [{"message": {"content": _answer}, "finish_reason": "stop"}]
                }

            with _MockVisionServer(_ok) as srv:
                model = f"vision-ok-{abs(hash(answer)) % 9973}"
                res = probe_vision_capability(
                    {"provider": "compatible", "api_base": srv.base_url, "api_key": "k"},
                    model,
                    timeout_sec=10.0,
                )
                self.assertTrue(res["ok"], res)
                self.assertTrue(res["vision_supported"])
                self.assertEqual(res["reason"], "ok")
                self.assertEqual(res["probe_image"], {"width": 16, "height": 16})
                self.assertEqual(res["expected_color"], "GREEN")
                self.assertTrue(get_cached_vision_capability("compatible", srv.base_url, model))
                self.assertFalse(is_vision_marked_unsupported("compatible", srv.base_url, model))
                self.assertEqual(len(srv.requests), 1)
                content = srv.requests[0]["body"]["messages"][1]["content"]
                image_url = next(
                    item["image_url"]["url"] for item in content
                    if item.get("type") == "image_url"
                )
                raw = base64.b64decode(image_url.split(",", 1)[1])
                w, h, rgba = decode_png_rgba(raw, prefer_pillow=False)
                self.assertEqual((w, h), (16, 16))
                self.assertEqual(tuple(rgba[:4]), (0, 200, 0, 255))

    def test_probe_200_silent_ignore_or_wrong_color_caches_no_vision(self) -> None:
        for answer in ("RED", "BLUE", "", "I cannot see the image.", "not sure", "maybe green or red"):
            reset_endpoint_param_caps()

            def _responder(_rec, _answer=answer):
                return 200, {
                    "choices": [{"message": {"content": _answer}, "finish_reason": "stop"}]
                }

            with _MockVisionServer(_responder) as srv:
                model = f"silent-proxy-{abs(hash(answer)) % 9973}"
                r1 = probe_vision_capability(
                    {"provider": "compatible", "api_base": srv.base_url, "api_key": "k"},
                    model,
                    timeout_sec=10.0,
                )
                self.assertFalse(r1["ok"], answer)
                self.assertFalse(r1["vision_supported"], answer)
                self.assertEqual(r1["reason"], "vision_content_mismatch", answer)
                self.assertIn(r1["detail"], {
                    "empty_response", "refusal_no_vision", "ambiguous_or_no_color",
                    "wrong_color:RED", "wrong_color:BLUE",
                })
                self.assertTrue(is_vision_marked_unsupported("compatible", srv.base_url, model))
                self.assertIs(get_cached_vision_capability("compatible", srv.base_url, model), False)
                r2 = probe_vision_capability(
                    {"provider": "compatible", "api_base": srv.base_url, "api_key": "k"},
                    model,
                )
                self.assertTrue(r2["cached"])
                self.assertFalse(r2["vision_supported"])
                self.assertEqual(len(srv.requests), 1)

    def test_probe_400_422_cache_no_vision_but_429_5xx_do_not_poison(self) -> None:
        for status, detail in ((400, "does not support image_url"), (422, "image input invalid")):
            reset_endpoint_param_caps()

            def _reject(_rec, _status=status, _detail=detail):
                return _status, {"error": {"message": _detail}}

            with _MockVisionServer(_reject) as srv:
                model = f"reject-{status}"
                res = probe_vision_capability(
                    {"provider": "compatible", "api_base": srv.base_url, "api_key": "k"},
                    model,
                )
                self.assertFalse(res["vision_supported"])
                self.assertEqual(res["reason"], "vision_unsupported")
                self.assertTrue(is_vision_marked_unsupported("compatible", srv.base_url, model))

        for status in (429, 500, 503):
            reset_endpoint_param_caps()

            def _transient(_rec, _status=status):
                return _status, {"error": {"message": "rate limited / overloaded"}}

            with _MockVisionServer(_transient) as srv:
                model = f"transient-{status}"
                res = probe_vision_capability(
                    {"provider": "compatible", "api_base": srv.base_url, "api_key": "k"},
                    model,
                )
                self.assertFalse(res["ok"])
                self.assertIsNone(res["vision_supported"])
                self.assertEqual(res["reason"], "http_error")
                self.assertFalse(is_vision_marked_unsupported("compatible", srv.base_url, model))
                self.assertIsNone(get_cached_vision_capability("compatible", srv.base_url, model))


class VisualPolishWriteScopeTests(unittest.TestCase):
    INDEX_BASE = (
        '<!doctype html><html><body>'
        '<button data-testid="game-start" data-input-id="IN_ACT" type="button">Start</button>'
        '<output data-testid="game-state" data-game-state="ready">准备</output>'
        '<canvas id="game-canvas"></canvas>'
        '<script type="module" src="./src/main.js"></script>'
        '</body></html>'
    )

    def test_web_allowed_visual_paths_pass(self) -> None:
        index_new = self.INDEX_BASE.replace('<canvas id="game-canvas"></canvas>',
                                           '<canvas id="game-canvas" style="border:0"></canvas>')
        base = {
            "game/styles.css": "body{background:#fff}\n",
            "game/index.html": self.INDEX_BASE,
            "game/src/modules/renderer.js": "export function render(){}\n",
            "game/src/modules/hud_view.js": "export const v=1;\n",
            "game/assets/art/hero.svg": "<svg/>",
        }
        new = {
            "game/styles.css": "body{background:#f4f3ef}\n",
            "game/index.html": index_new,
            "game/src/modules/renderer.js": "export function render(){ draw(); }\n",
            "game/src/modules/hud_view.js": "export const v=2;\n",
            "game/assets/art/hero.svg": "<svg><!-- improved --></svg>",
        }
        res = validate_visual_polish_write_scope("html5-web", list(new.keys()), base, new)
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual(set(res["allowed_paths"]), set(new.keys()))

    def test_web_rejects_logic_platform_tests_theme_and_non_visual_modules(self) -> None:
        bad_paths = [
            "game/src/modules/runtime_core.js",
            "game/src/modules/game_state.ts",
            "game/src/modules/contract_registry.js",
            "game/src/systems/sys-001/sys-001_system.json",
            "game/src/platform/html5_media_runtime.mjs",
            "game/styles/theme_tokens.css",
            "game/tests/run_smoke.test.mjs",
            "game/tools/build_check.mjs",
            "contracts/acceptance.json",
            "game/src/modules/logic_engine.js",
            "game/src/modules/../../systems/sys-001/evil.js",
            "C:\\temp\\game\\styles.css",
        ]
        for path in bad_paths:
            res = validate_visual_polish_write_scope(
                "web-canvas-ts",
                [path],
                {path: "old"},
                {path: "new"},
            )
            self.assertFalse(res["ok"], path)
            self.assertTrue(res["violations"], path)
            self.assertNotIn(path, res["allowed_paths"])

    def test_web_index_contract_hook_protection(self) -> None:
        # Style-only edit preserving hooks is allowed.
        style_new = self.INDEX_BASE.replace("<body>", '<body style="margin:0">')
        ok = validate_visual_polish_write_scope(
            "html5-web", ["game/index.html"],
            {"game/index.html": self.INDEX_BASE},
            {"game/index.html": style_new},
        )
        self.assertTrue(ok["ok"], ok["errors"])

        mutations = [
            self.INDEX_BASE.replace('data-testid="game-start"', 'data-testid="start-btn"'),
            self.INDEX_BASE.replace('data-testid="game-state"', 'data-testid="state-out"'),
            self.INDEX_BASE.replace('data-game-state="ready"', 'data-phase="ready"'),
            self.INDEX_BASE.replace('data-input-id="IN_ACT"', 'data-action="IN_ACT"'),
            self.INDEX_BASE.replace('type="module"', 'type="text/javascript"'),
            self.INDEX_BASE.replace('./src/main.js', './src/other.js'),
        ]
        for mutated in mutations:
            res = validate_visual_polish_write_scope(
                "html5-web", ["game/index.html"],
                {"game/index.html": self.INDEX_BASE},
                {"game/index.html": mutated},
            )
            self.assertFalse(res["ok"], mutated)
            self.assertTrue(any(
                v.get("code") == "index_contract_hook_violation" for v in res["violations"]
            ))

    def test_deletion_rejected(self) -> None:
        res = validate_visual_polish_write_scope(
            "html5-web", ["game/styles.css", "game/index.html"],
            {"game/styles.css": "a{}", "game/index.html": self.INDEX_BASE},
            {"game/index.html": self.INDEX_BASE},
        )
        self.assertFalse(res["ok"])
        self.assertTrue(any(v.get("code") == "deleted_file" for v in res["violations"]))

    def test_godot_visual_scope_and_hooks(self) -> None:
        main_base = (
            'extends Node2D\n'
            'var se_state: String = "playing"\n'
            'func se_drive(action: String) -> void:\n'
            '\tif action == "finish":\n'
            '\t\tvar rt = RuleRuntime.create_runtime([])\n'
            '\t\tse_state = "won"\n'
            'func _draw() -> void:\n'
            '\tdraw_rect(Rect2(0, 0, 10, 10), Color("#ffffff"))\n'
        )
        main_visual_new = main_base.replace('Color("#ffffff")', 'Color("#f4f3ef")')
        tscn_base = (
            '[gd_scene load_steps=2 format=3]\n'
            '[ext_resource type="Script" path="res://src/main.gd" id="1"]\n'
            '[node name="Main" type="Node2D"]\n'
            'script = ExtResource("1")\n'
        )
        tscn_new = tscn_base.replace('name="Main"', 'name="MainVisual"')
        base = {
            "game/assets/art/hero.svg": "<svg/>",
            "game/resources/theme_tokens.gd": "const A = 1\n",
            "game/src/main.gd": main_base,
            "game/scenes/main.tscn": tscn_base,
            "game/materials/hud.tres": "resource_name = \"hud\"\n",
            "game/shaders/glow.gdshader": "shader_type canvas_item;\n",
        }
        new = {
            "game/assets/art/hero.svg": "<svg><!-- new --></svg>",
            "game/resources/theme_tokens.gd": "const A = 2\n",
            "game/src/main.gd": main_visual_new,
            "game/scenes/main.tscn": tscn_new,
            "game/materials/hud.tres": "resource_name = \"hud2\"\n",
            "game/shaders/glow.gdshader": "shader_type canvas_item;\nuniform float a = 1.0;\n",
        }
        ok = validate_visual_polish_write_scope("godot4-2d", list(new.keys()), base, new)
        self.assertTrue(ok["ok"], ok["errors"])

        for bad_path in (
            "game/src/systems/sys-001/sys-001_system.json",
            "game/tests/run_smoke.gd",
            "game/tools/scenario_replay.gd",
            "contracts/acceptance.json",
        ):
            res = validate_visual_polish_write_scope(
                "godot4-2d", [bad_path], {bad_path: "old"}, {bad_path: "new"}
            )
            self.assertFalse(res["ok"], bad_path)

        # Removing se_state / se_drive / rule chain must be hard-rejected.
        broken = main_base.replace('var se_state: String = "playing"\n', "")
        broken = broken.replace('func se_drive(action: String) -> void:\n', "")
        broken = broken.replace("var rt = RuleRuntime.create_runtime([])\n", "")
        res_bad = validate_visual_polish_write_scope(
            "godot4-2d", ["game/src/main.gd"],
            {"game/src/main.gd": main_base},
            {"game/src/main.gd": broken},
        )
        self.assertFalse(res_bad["ok"])
        self.assertTrue(any(
            v.get("code") == "godot_contract_hook_violation" for v in res_bad["violations"]
        ))
        # Removing scene script binding must be rejected.
        res_tscn = validate_visual_polish_write_scope(
            "godot4-2d", ["game/scenes/main.tscn"],
            {"game/scenes/main.tscn": tscn_base},
            {"game/scenes/main.tscn": '[gd_scene load_steps=2 format=3]\n[node name="Main" type="Node2D"]\n'},
        )
        self.assertFalse(res_tscn["ok"])

    def test_feature_switch_defaults_on(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_VISUAL_POLISH_V1", None)
            self.assertTrue(visual_polish_v1_enabled())
        with patch.dict(os.environ, {"SE_VISUAL_POLISH_V1": "0"}):
            self.assertFalse(visual_polish_v1_enabled())
        with patch.dict(os.environ, {"SE_VISUAL_POLISH_V1": "1"}):
            self.assertTrue(visual_polish_v1_enabled())


def _vlm_review(p0_count: int, mean: float) -> Dict[str, Any]:
    defects = [
        {
            "severity": "P0_BLOCKER",
            "dimension": "occlusion_and_clipping",
            "frame": "01_ready",
            "region_bbox_norm": [0.1, 0.1, 0.5, 0.5],
            "issue": "核心判定区被遮挡",
            "concrete_fix": "调整图层顺序",
        }
        for _ in range(int(p0_count))
    ]
    return {
        "schema_version": "visual_review/v1",
        "visual_vlm_status": "REVIEWED",
        "reviewer_model": "mock-vlm",
        "verdict": "REWORK_REQUIRED" if p0_count else "PASS",
        "scores": {dim: mean for dim in VISUAL_RUBRIC_DIMENSIONS},
        "mean_score": mean,
        "defects": defects,
        "p0_count": int(p0_count),
        "p1_count": 0,
        "p2_count": 0,
        "downgraded_p0_count": 0,
        "summary": "mock visual review",
    }


def _make_workspace(root: Path) -> Path:
    ws = root / "ws"
    (ws / "game" / "src" / "modules").mkdir(parents=True)
    (ws / "game" / "styles.css").write_text("body { background: #f4f3ef; }\n", encoding="utf-8")
    (ws / "game" / "index.html").write_text(
        '<!doctype html><html><body><button data-testid="game-start">Start</button>'
        '<output data-testid="game-state" data-game-state="playing">playing</output>'
        '<script type="module" src="./src/main.js"></script></body></html>',
        encoding="utf-8",
    )
    (ws / "game" / "src" / "modules" / "renderer.js").write_text(
        "export function render(ctx) { ctx.fillRect(0,0,10,10); }\n", encoding="utf-8"
    )
    return ws


class VisualPolishLoopTests(unittest.TestCase):
    def _initial_report(self) -> Dict[str, Any]:
        return {
            "engine": "web-canvas-ts",
            "passed": False,
            "failed_checks": ["VIS.CONTRAST_WCAG"],
            "frames": [
                {"state": "ready", "path": "before_ready.png", "width": 100, "height": 50},
                {"state": "playing", "path": "before_playing.png", "width": 100, "height": 50},
            ],
            "visual_style_contract": compile_visual_style_contract({"render_mode": "procedural_vector"}),
            "visual_rework_guidance": [
                {
                    "severity": "P0_BLOCKER",
                    "frame": "01_ready",
                    "region_bbox_norm": [0.1, 0.1, 0.5, 0.5],
                    "issue": "低对比标题",
                    "concrete_fix": "提高对比度",
                }
            ],
        }

    def test_loop_atomic_rollback_on_logic_regression(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-loop-rb-") as tmp:
            root = Path(tmp)
            ws = _make_workspace(root)
            baseline = (ws / "game" / "src" / "modules" / "renderer.js").read_text(encoding="utf-8")
            producer_calls: List[int] = []
            verify_calls: List[int] = []

            def producer(payload):
                producer_calls.append(payload["round_index"])
                return {
                    "files": {
                        "game/src/modules/renderer.js": "export function render() { /* broken */ }\n"
                    },
                    "summary": "polish renderer",
                }

            def verifier(workspace, round_index, **_kwargs):
                verify_calls.append(round_index)
                return {
                    "logic_ok": False,
                    "logic_errors": ["scenario_replay failed: ST_GAME_PHASE mismatch"],
                    "visual_report": {
                        "passed": True,
                        "failed_checks": [],
                        "frames": [{"state": "ready", "path": "after_ready.png", "width": 100, "height": 50}],
                    },
                }

            result = run_visual_polish_loop(
                {"head_commit": "abc123", "worktree": str(ws)},
                compile_visual_style_contract({"render_mode": "procedural_vector"}),
                self._initial_report(),
                producer,
                verifier,
                max_rounds=2,
                engine="web-canvas-ts",
                workspace=ws,
            )
            self.assertFalse(result["accepted"])
            self.assertEqual(result["status"], "rolled_back")
            self.assertIn("logic_regression", result["rollback_reason"])
            self.assertEqual(producer_calls, [1])
            self.assertEqual(verify_calls, [1])
            self.assertEqual(
                (ws / "game" / "src" / "modules" / "renderer.js").read_text(encoding="utf-8"),
                baseline,
            )
            self.assertEqual(len(result["polish_history"]), 1)
            self.assertFalse(result["polish_history"][0]["logic_ok"])
            frames = result["before_after_frames"]
            self.assertEqual(frames["before"][0]["path"], "before_ready.png")
            self.assertEqual(frames["after"][0]["path"], "after_ready.png")
            self.assertTrue(frames["baseline_restored"])

    def test_loop_rejects_write_scope_violation_without_verify(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-loop-scope-") as tmp:
            root = Path(tmp)
            ws = _make_workspace(root)
            verify_calls: List[int] = []

            def producer(_payload):
                return {"files": {"game/src/modules/runtime_core.js": "export const bad = true;\n"}}

            def verifier(workspace, round_index, **_kwargs):
                verify_calls.append(round_index)
                return {"logic_ok": True, "visual_report": {"passed": True, "failed_checks": []}}

            result = run_visual_polish_loop(
                str(ws), self._initial_report()["visual_style_contract"],
                self._initial_report(), producer, verifier,
                max_rounds=2, engine="html5-web", workspace=ws,
            )
            self.assertFalse(result["accepted"])
            self.assertEqual(result["status"], "write_scope_rejected")
            self.assertIn("write_scope_violation", result["rollback_reason"])
            self.assertEqual(verify_calls, [])
            self.assertFalse((ws / "game" / "src" / "modules" / "runtime_core.js").exists())
            self.assertFalse(result["polish_history"][0]["write_scope_ok"])

    def test_loop_accepts_zero_regression_visual_fix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-loop-ok-") as tmp:
            root = Path(tmp)
            ws = _make_workspace(root)
            seen_payloads: List[Dict[str, Any]] = []

            def producer(payload):
                seen_payloads.append(payload)
                return {
                    "files": {"game/styles.css": "body { background: #f4f3ef; color: #1b2a30; }\n"},
                    "summary": "raise contrast",
                }

            def verifier(workspace, round_index, **_kwargs):
                css = (Path(workspace) / "game" / "styles.css").read_text(encoding="utf-8")
                self.assertIn("#1b2a30", css)
                return {
                    "logic_ok": True,
                    "visual_report": {
                        "passed": True,
                        "failed_checks": [],
                        "frames": [{"state": "ready", "path": "after_ready.png", "width": 100, "height": 50}],
                        "visual_vlm_review": _vlm_review(0, 4.5),
                    },
                }

            result = run_visual_polish_loop(
                "head-commit-xyz",
                self._initial_report()["visual_style_contract"],
                self._initial_report(),
                producer,
                verifier,
                max_rounds=2,
                engine="web-canvas-ts",
                workspace=ws,
            )
            self.assertTrue(result["accepted"], result)
            self.assertEqual(result["status"], "passed")
            self.assertEqual(result["accepted_round"], 1)
            self.assertFalse(result["disposition_required"])
            self.assertFalse(result["blocking"])
            self.assertEqual(len(result["polish_history"]), 1)
            self.assertTrue(result["polish_history"][0]["accepted"])
            self.assertTrue(result["final_visual_report"]["passed"])
            self.assertIn("#1b2a30", (ws / "game" / "styles.css").read_text(encoding="utf-8"))
            self.assertEqual(result["before_after_frames"]["after"][0]["path"], "after_ready.png")
            self.assertFalse(result["before_after_frames"]["baseline_restored"])
            self.assertTrue(seen_payloads)
            self.assertIn("visual_style_contract", seen_payloads[0])
            self.assertIn("prompt", seen_payloads[0])
            self.assertIn("禁止修改", seen_payloads[0]["prompt"])
            self.assertIn("game/styles.css", seen_payloads[0]["source_files"])
            self.assertIn("game/index.html", seen_payloads[0]["source_files"])

    def test_loop_second_round_non_converging_triggers_disposition(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-loop-nc-") as tmp:
            root = Path(tmp)
            ws = _make_workspace(root)
            baseline_css = (ws / "game" / "styles.css").read_text(encoding="utf-8")
            producer_calls: List[int] = []

            def producer(payload):
                producer_calls.append(payload["round_index"])
                return {
                    "files": {
                        "game/styles.css": f"body {{ background: #f4f3ef; /* round {payload['round_index']} */ }}\n"
                    }
                }

            def verifier(workspace, round_index, **_kwargs):
                return {
                    "logic_ok": True,
                    "visual_report": {
                        "passed": True,
                        "failed_checks": [],
                        "frames": [{"state": "ready", "path": f"round{round_index}.png", "width": 100, "height": 50}],
                        "visual_vlm_review": _vlm_review(2, 2.0 + 0.1 * (round_index - 1)),
                    },
                }

            result = run_visual_polish_loop(
                str(ws),
                self._initial_report()["visual_style_contract"],
                self._initial_report(),
                producer,
                verifier,
                max_rounds=2,
                engine="web-canvas-ts",
                workspace=ws,
            )
            self.assertFalse(result["accepted"])
            self.assertTrue(result["disposition_required"])
            self.assertEqual(result["status"], "disposition_required")
            self.assertIn("visual_non_converging", result["rollback_reason"])
            self.assertEqual(producer_calls, [1, 2])
            self.assertEqual(len(result["polish_history"]), 2)
            self.assertTrue(result["polish_history"][1]["gate_reason"] == "visual_non_converging")
            self.assertEqual(
                (ws / "game" / "styles.css").read_text(encoding="utf-8"), baseline_css
            )
            self.assertTrue(result["before_after_frames"]["baseline_restored"])

    def test_loop_max_rounds_with_p0_remaining_requires_human_disposition(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-loop-max-") as tmp:
            root = Path(tmp)
            ws = _make_workspace(root)
            baseline_css = (ws / "game" / "styles.css").read_text(encoding="utf-8")

            def producer(payload):
                return {
                    "files": {
                        "game/styles.css": f"body {{ /* attempt {payload['round_index']} */ }}\n"
                    }
                }

            def verifier(workspace, round_index, **_kwargs):
                # P0 decreases 2 -> 1 and mean jumps +1.0, so not non-converging,
                # but the 2-round budget is exhausted with P0 still present.
                return {
                    "logic_ok": True,
                    "visual_report": {
                        "passed": True,
                        "failed_checks": [],
                        "frames": [{"state": "ready", "path": f"max{round_index}.png", "width": 100, "height": 50}],
                        "visual_vlm_review": _vlm_review(2 if round_index == 1 else 1, 2.0 if round_index == 1 else 3.0),
                    },
                }

            result = run_visual_polish_loop(
                str(ws),
                self._initial_report()["visual_style_contract"],
                self._initial_report(),
                producer,
                verifier,
                max_rounds=2,
                engine="web-canvas-ts",
                workspace=ws,
            )
            self.assertFalse(result["accepted"])
            self.assertTrue(result["disposition_required"])
            self.assertEqual(result["status"], "disposition_required")
            self.assertIn("visual_polish_budget_exhausted", result["rollback_reason"])
            self.assertEqual(
                (ws / "game" / "styles.css").read_text(encoding="utf-8"), baseline_css
            )
            self.assertEqual(len(result["polish_history"]), 2)

    def test_prompt_builder_is_bounded_and_mentions_write_scope(self) -> None:
        prompt = build_visual_polish_prompt(
            "html5-web",
            compile_visual_style_contract({"render_mode": "procedural_vector"}),
            self._initial_report(),
            {"game/styles.css": "x" * (int(limits.VISUAL_POLISH_MAX_FILE_BYTES) + 100)},
            round_index=1,
        )
        self.assertLessEqual(len(prompt), int(limits.VISUAL_POLISH_PROMPT_MAX_CHARS))
        self.assertIn("严禁修改任何逻辑", prompt)
        self.assertIn("data-testid", prompt)
        self.assertIn("se_state", prompt)


class QaFinalVisualPolishWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="item46-3a-qafinal-")
        self.root = Path(self._tmp.name)
        self.merger = TotalMerger(self.root / "state")
        self.bundle = load_handoff_bundle(FIXTURE_HANDOFF)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_qa_final_scenario(
        self,
        *,
        l1_visual_passed: bool,
        runner=None,
        env_override: Optional[str] = None,
        runner_result: Optional[Dict[str, Any]] = None,
    ):
        proj = "proj-vis-p3a"
        spec = "v1.0.0"
        git = self.merger._git(proj, spec)
        git.ensure_initialized(proj, spec)
        repo = git.repo_dir
        (repo / "game" / "src").mkdir(parents=True, exist_ok=True)
        (repo / "game" / "index.html").write_text(
            '<!doctype html><html><body><button data-testid="game-start">Start</button>'
            '<output data-testid="game-state" data-game-state="playing">playing</output>'
            '<script type="module" src="./src/main.js"></script></body></html>',
            encoding="utf-8",
        )
        (repo / "game" / "src" / "main.js").write_text("export const ready = true;\n", encoding="utf-8")
        git.commit_all("seed game", task_id="SEED")
        head_commit = _tm_mod.clean_head(git)
        head_tree = _tm_mod.head_tree(git, head_commit)
        self.merger.store.ensure_integration(proj, spec, str(repo), state="READY_FOR_QA_FINAL")
        self.merger.store.update_integration(
            proj, spec, state="READY_FOR_QA_FINAL",
            head_commit=head_commit, head_tree=head_tree,
            expected_groups=[],
            completion={
                "mode": "declared", "by": "test",
                "at": "2027-01-02T00:00:00Z", "rework_generation": 0,
            },
        )
        self.merger.visual_polish_runner = runner
        runner_calls: List[Dict[str, Any]] = []

        def _runner(checkout, context):
            runner_calls.append({"checkout": Path(checkout), "context": context})
            if runner_result is not None:
                return dict(runner_result)
            if runner is not None:
                return runner(checkout, context)
            return {"status": "not_needed", "accepted": False}

        self.merger.visual_polish_runner = _runner if runner is not None else None

        def _fake_collect(checkout, bund, engine, output_dir, release_contract=None):
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            png = out / "01_ready.png"
            png.write_bytes(encode_png_rgba(8, 8, b"\x20\x60\x90\xff" * 64))
            bundle_data = {
                "schema_version": "visual_capture/v1",
                "engine": "web-canvas-ts",
                "captured": True,
                "frames": [{"state": "ready", "path": str(png), "width": 8, "height": 8}],
                "viewport": {"width": 1280, "height": 720},
            }
            bp = out / "visual_capture_bundle.json"
            bp.write_text(json.dumps(bundle_data), encoding="utf-8")
            return {
                "schema_version": "visual_l1_report/v1",
                "enabled": True,
                "explicit_contract": True,
                "engine": "web-canvas-ts",
                "captured": True,
                "skip_reason": "",
                "passed": l1_visual_passed,
                "failed_checks": [] if l1_visual_passed else ["VIS.CONTRAST_WCAG"],
                "capture_bundle_path": str(bp),
                "frames": bundle_data["frames"],
                "viewport": {"width": 1280, "height": 720},
                "visual_style_contract": {
                    "schema_version": "visual_style_contract/v1",
                    "render_mode": "procedural_vector",
                    "palette_tokens": {"page_bg": "#F2EFE8", "ink_primary": "#1B2A30"},
                },
                "checks": {
                    "captured": True,
                    "passed": l1_visual_passed,
                    "failed_checks": [] if l1_visual_passed else ["VIS.CONTRAST_WCAG"],
                    "check_records": [],
                },
            }

        qa_cfg = {
            "mode": "api", "adapter": "api", "provider": "compatible",
            "model": "real-qa-model", "api_base": "http://127.0.0.1:9/v1", "api_key": "k",
        }
        env_patch = (
            patch.dict(os.environ, {"SE_VISUAL_POLISH_V1": env_override}, clear=False)
            if env_override is not None
            else patch.dict(os.environ, {}, clear=False)
        )
        with (
            env_patch,
            patch.object(self.merger, "_raise_if_blocked", return_value=None),
            patch.object(self.merger, "_frozen_scenarios", return_value=None),
            patch.object(self.merger, "_release_contract", return_value=None),
            patch.object(self.merger, "_qa_config", return_value=qa_cfg),
            patch.object(
                self.merger, "_acceptance_evidence",
                return_value={"legacy_plan": False, "acceptance_basis_valid": True},
            ),
            patch.object(
                self.merger, "_release_gate",
                return_value=(SimpleNamespace(engine="web-canvas-ts"), {"ok": True}),
            ),
            patch.object(self.merger, "_collect_visual_report", side_effect=_fake_collect),
            patch.object(
                self.merger, "_augment_visual_report_with_vlm",
                side_effect=lambda visual, **kwargs: visual,
            ),
            patch.object(
                _tm_mod, "run_release_entry",
                return_value=("html", [{"case": "c1", "outcome": "win"}]),
            ),
            patch.object(
                self.merger._manager, "run_build_and_smoke",
                return_value=(
                    True,
                    SimpleNamespace(
                        check_id="INTEG.BUILD.SMOKE", result="PASS", run_mode="REAL",
                        model_dump=lambda mode="json": {
                            "check_id": "INTEG.BUILD.SMOKE", "result": "PASS", "run_mode": "REAL",
                        },
                    ),
                    "ok.log",
                ),
            ),
            patch.object(
                _tm_mod, "run_level1_checks",
                return_value=Level1Report(passed=True, check_records=[], details={}),
            ),
            patch.object(
                _tm_mod, "run_level2_qa",
                return_value=Level2Report(
                    decision="PASS", reviewer_model="real-code-qa",
                    findings=[], notes="code ok",
                ),
            ),
        ):
            sess = SessionState(
                project_id=proj, spec_version=spec,
                canonical_sha256=self.bundle.manifest.canonical_sha256,
                scope_tier=self.bundle.manifest.scope_tier,
                handoff_dir=str(FIXTURE_HANDOFF),
                tech_profile=TechProfile(
                    engine_plugin_id="web-canvas-ts",
                    engine_selection_source="human_gate_g1",
                ),
            )
            report = self.merger.run_qa_final(
                proj, spec, triggered_by="test", session=sess, bundle=self.bundle
            )
        return report, runner_calls, head_commit

    def test_default_no_runner_keeps_zero_regression_compat(self) -> None:
        report, runner_calls, _ = self._run_qa_final_scenario(l1_visual_passed=True)
        self.assertTrue(report.passed, report.blocking_reasons)
        self.assertEqual(runner_calls, [])
        self.assertNotIn("visual_polish", report.visual_report)
        self.assertNotIn("polish_history", report.visual_report)

    def test_injected_runner_accepts_polish_and_writes_history_frames(self) -> None:
        def _runner(checkout, context):
            self.assertTrue(Path(checkout).is_dir())
            self.assertIn("logic_green_baseline", context)
            self.assertIn("initial_visual_report", context)
            return {
                "status": "passed",
                "accepted": True,
                "rounds_attempted": 1,
                "disposition_required": False,
                "rollback_reason": "",
                "polish_history": [{"round": 1, "status": "accepted", "logic_ok": True}],
                "before_after_frames": {
                    "before": [{"state": "ready", "path": "before.png"}],
                    "after": [{"state": "ready", "path": "after.png"}],
                    "baseline_restored": False,
                },
                "final_visual_report": {
                    "passed": True,
                    "failed_checks": [],
                    "checks": {"captured": True, "passed": True, "failed_checks": [], "check_records": []},
                    "frames": [{"state": "ready", "path": "after.png", "width": 64, "height": 48}],
                    "visual_vlm_status": "SKIPPED_AFTER_POLISH",
                    "visual_vlm_review": {
                        "visual_vlm_status": "SKIPPED_AFTER_POLISH",
                        "verdict": "PASS",
                        "summary": "polish ok",
                    },
                },
            }

        report, runner_calls, head_commit = self._run_qa_final_scenario(
            l1_visual_passed=False, runner=_runner
        )
        self.assertTrue(report.passed, report.blocking_reasons)
        self.assertEqual(len(runner_calls), 1)
        ctx = runner_calls[0]["context"]
        self.assertEqual(ctx["logic_green_baseline"]["head_commit"], head_commit)
        self.assertEqual(ctx["project_id"], "proj-vis-p3a")
        self.assertEqual(ctx["engine"], "web-canvas-ts")
        vr = report.visual_report
        self.assertEqual(vr["visual_polish_status"], "passed")
        self.assertTrue(vr["visual_polish_accepted"])
        self.assertEqual(vr["polish_history"][0]["status"], "accepted")
        self.assertEqual(vr["before_after_frames"]["after"][0]["path"], "after.png")
        self.assertTrue(any("visual_polish_accepted" in n for n in report.verification_notes))
        self.assertFalse(any(str(b).startswith("visual_l1_checks_failed:") for b in report.blocking_reasons))

    def test_injected_runner_rollback_keeps_original_block(self) -> None:
        def _runner(_checkout, _context):
            return {
                "status": "rolled_back",
                "accepted": False,
                "rounds_attempted": 1,
                "disposition_required": False,
                "rollback_reason": "logic_regression: scenario replay failed",
                "polish_history": [
                    {"round": 1, "status": "rolled_back", "logic_ok": False,
                     "rollback_reason": "logic_regression: scenario replay failed"}
                ],
                "before_after_frames": {
                    "before": [{"state": "ready", "path": "before.png"}],
                    "after": [{"state": "ready", "path": "attempt.png"}],
                    "baseline_restored": True,
                },
            }

        report, runner_calls, _ = self._run_qa_final_scenario(
            l1_visual_passed=False, runner=_runner
        )
        self.assertFalse(report.passed)
        self.assertEqual(len(runner_calls), 1)
        self.assertTrue(any(str(b).startswith("visual_l1_checks_failed:") for b in report.blocking_reasons))
        vr = report.visual_report
        self.assertEqual(vr["visual_polish_status"], "rolled_back")
        self.assertFalse(vr["visual_polish_accepted"])
        self.assertIn("logic_regression", vr["visual_polish_rollback_reason"])
        self.assertEqual(vr["polish_history"][0]["status"], "rolled_back")
        self.assertTrue(vr["before_after_frames"]["baseline_restored"])
        self.assertTrue(any("visual_polish_rolled_back" in n for n in report.verification_notes))

    def test_env_switch_disables_injected_runner(self) -> None:
        def _runner(_checkout, _context):
            raise AssertionError("runner must not be called when env switch is 0")

        report, runner_calls, _ = self._run_qa_final_scenario(
            l1_visual_passed=False, runner=_runner, env_override="0"
        )
        self.assertFalse(report.passed)
        self.assertEqual(runner_calls, [])
        self.assertEqual(report.visual_report["visual_polish_status"], "disabled_by_env")


def _minimal_godot_project(game: Path) -> None:
    (game / "scenes").mkdir(parents=True, exist_ok=True)
    (game / "src").mkdir(parents=True, exist_ok=True)
    (game / "project.godot").write_text(
        '; Engine configuration file.\nconfig_version=5\n\n'
        '[application]\nconfig/name="MinimalVisual"\nrun/main_scene="res://scenes/main.tscn"\n\n'
        '[display]\nwindow/size/viewport_width=1280\nwindow/size/viewport_height=720\n\n'
        '[rendering]\nenvironment/defaults/default_clear_color=Color(0.09, 0.12, 0.16, 1)\n',
        encoding="utf-8",
    )
    (game / "scenes" / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n'
        '[ext_resource type="Script" path="res://src/main.gd" id="1_main"]\n\n'
        '[node name="Main" type="Node2D"]\n'
        'script = ExtResource("1_main")\n',
        encoding="utf-8",
    )
    (game / "src" / "main.gd").write_text(
        'extends Node2D\n\n'
        'var se_state: String = "playing"\n'
        'var _elapsed: float = 0.0\n\n'
        'func _process(delta: float) -> void:\n'
        '\t_elapsed += delta\n'
        '\tqueue_redraw()\n\n'
        'func _draw() -> void:\n'
        '\tdraw_rect(Rect2(0, 0, 1280, 720), Color("#f4f3ef"))\n'
        '\tdraw_rect(Rect2(60, 60, 240, 120), Color("#2e6f7e"))\n'
        '\tif se_state == "won":\n'
        '\t\tdraw_rect(Rect2(300, 180, 600, 360), Color("#1f8a5b"))\n'
        '\t\tdraw_circle(Vector2(600, 360), 120, Color("#f4f3ef"))\n'
        '\telse:\n'
        '\t\tdraw_circle(Vector2(400 + fmod(_elapsed * 220.0, 400.0), 360), 70, Color("#b83227"))\n'
        '\t\tdraw_line(Vector2(60, 360), Vector2(1220, 360), Color("#1b2a30"), 4.0)\n\n'
        'func se_drive(action: String) -> void:\n'
        '\tif action == "finish" and se_state == "playing":\n'
        '\t\tse_state = "won"\n',
        encoding="utf-8",
    )


class GodotVisualCaptureTests(unittest.TestCase):
    def test_capture_command_never_headless_and_uses_gl_compatibility(self) -> None:
        cmd = build_godot_visual_capture_command(
            "godot.exe", "proj", "out", platform_name="win32"
        )
        self.assertFalse(any("--headless" in str(a) for a in cmd))
        self.assertIn("--rendering-method", cmd)
        self.assertEqual(cmd[cmd.index("--rendering-method") + 1], "gl_compatibility")
        self.assertIn("--windowed", cmd)
        self.assertEqual(cmd[cmd.index("--position") + 1], "-32000,-32000")
        self.assertEqual(cmd[cmd.index("--resolution") + 1], "1280x720")

        linux_xvfb = build_godot_visual_capture_command(
            "godot", "proj", "out", platform_name="linux",
            has_display=False, has_xvfb=True,
        )
        self.assertEqual(linux_xvfb[:3], ["xvfb-run", "-a", "godot"])
        self.assertFalse(any("--headless" in str(a) for a in linux_xvfb))

        linux_nodisp = build_godot_visual_capture_command(
            "godot", "proj", "out", platform_name="linux",
            has_display=False, has_xvfb=False,
        )
        self.assertEqual(linux_nodisp, [])

    def test_capture_honest_skip_when_project_or_godot_missing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-godot-skip-") as tmp:
            root = Path(tmp)
            missing_project = capture_godot_visual_frames(
                root, output_dir=root / "out", godot_executable="__no_such_godot__"
            )
            self.assertFalse(missing_project.captured)
            self.assertEqual(missing_project.skip_reason, "missing_project")
            game = root / "game"
            (game / "src").mkdir(parents=True)
            (game / "project.godot").write_text("config_version=5\n", encoding="utf-8")
            missing_exe = capture_godot_visual_frames(
                root, output_dir=root / "out", godot_executable="__no_such_godot__"
            )
            self.assertFalse(missing_exe.captured)
            self.assertEqual(missing_exe.skip_reason, "configured_godot_not_found")
            self.assertEqual(missing_exe.frames, [])

    def test_capture_rejects_all_black_frame_instead_of_fake_green(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-godot-black-") as tmp:
            root = Path(tmp)
            _minimal_godot_project(root / "game")
            out = root / "out"

            def _fake_run(cmd, **_kwargs):
                out.mkdir(parents=True, exist_ok=True)
                black_png = encode_png_rgba(16, 16, b"\x00\x00\x00\xff" * 256)
                (out / "01_ready.png").write_bytes(black_png)
                telemetry = {
                    "engine": "godot4-2d",
                    "viewport": {"width": 1280, "height": 720},
                    "frames": [{
                        "state": "ready", "file": "01_ready.png", "actual_state": "playing",
                        "width": 16, "height": 16, "texts": [], "nodes": [],
                    }],
                    "errors": [], "passed": True,
                }
                (out / "se_godot_visual_telemetry.json").write_text(
                    json.dumps(telemetry), encoding="utf-8"
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch(
                    "execution_plane.godot_release_entry._find_godot_capture_executable",
                    return_value=("fake-godot.exe", "4.7.2"),
                ),
                patch("execution_plane.godot_release_entry.subprocess.run", side_effect=_fake_run),
            ):
                bundle = capture_godot_visual_frames(
                    root, output_dir=out, timeout_sec=10,
                )
            self.assertFalse(bundle.captured)
            self.assertIn("blank_or_black_frame", bundle.skip_reason)
            self.assertEqual(bundle.frames, [])

    def test_real_godot_offscreen_capture_produces_non_black_png(self) -> None:
        exe, _ver = _find_godot_capture_executable(None)
        if not exe:
            self.skipTest("当前主机未检测到 Godot 4 可执行文件")
        with tempfile.TemporaryDirectory(prefix="item46-3a-godot-real-") as tmp:
            root = Path(tmp)
            _minimal_godot_project(root / "game")
            out = root / "out"
            bundle = capture_godot_visual_frames(
                root, output_dir=out, timeout_sec=60, godot_executable=exe
            )
            self.assertTrue(bundle.captured, f"{bundle.skip_reason} {bundle.warnings}")
            self.assertEqual(bundle.engine, "godot4-2d")
            self.assertEqual(bundle.skip_reason, "")
            states = [f.state for f in bundle.frames]
            self.assertIn("ready", states)
            self.assertIn("playing", states)
            self.assertIn("terminal", states)
            self.assertTrue((out / "se_godot_visual_telemetry.json").is_file())
            self.assertEqual(bundle.viewport, {"width": 1280, "height": 720})
            for frame in bundle.frames:
                self.assertTrue(Path(frame.path).is_file(), frame.path)
                self.assertGreaterEqual(Path(frame.path).stat().st_size, 128)
                self.assertEqual((frame.width, frame.height), (1280, 720))
                self.assertGreater(float(frame.canvas_stats.get("non_bg_ratio") or 0.0), 0.0)
                self.assertTrue(
                    str(frame.canvas_stats.get("dominant_color") or "").upper() != "#000000"
                    or float(frame.canvas_stats.get("mean_luminance") or 0.0) > 0.0
                )
            # Godot capture is consumable by the deterministic L1 check suite.
            contract = compile_visual_style_contract(None, engine="godot4-2d")
            report = evaluate_visual_l1_checks(bundle, visual_style_contract=contract)
            self.assertTrue(report.captured)
            rec = next(r for r in report.check_records if r.check_id == "VIS.NON_BLANK")
            self.assertTrue(rec.passed, rec.violations)


class VisualModelRoutingTests(unittest.TestCase):
    def test_default_auto_routes_to_high_aesthetic_slot_and_keeps_five_slots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-route-") as tmp:
            store = ModelLibraryStore(Path(tmp) / "_model_library.json")
            snap = store.get_snapshot()
            self.assertEqual(len(snap["slots"]), 5)
            self.assertIsNone(snap.get("visual_craft"))
            slot_models = {s["slot"]: s["model"] for s in snap["slots"]}
            resolved = resolve_visual_polish_model(store)
            self.assertEqual(resolved["source"], "auto")
            self.assertEqual(resolved["resolved_from_slot"], "architect")
            self.assertEqual(resolved["model"], slot_models["architect"])
            self.assertEqual(resolved["slot"], "visual_craft")
            self.assertTrue(resolved["redacted"])
            self.assertNotIn("api_key", resolved)

    def test_advanced_visual_craft_override_in_store_and_roster(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item46-3a-route-ov-") as tmp:
            store = ModelLibraryStore(Path(tmp) / "_model_library.json")
            override = {
                "adapter": "api", "provider": "magpie",
                "model": "auto/kimi-k3.1-pro",
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key": "should-never-echo",
            }
            snap = store.update({"visual_craft": override})
            self.assertEqual(len(snap["slots"]), 5)
            self.assertIsNotNone(snap["visual_craft"])
            rendered = json.dumps(snap["visual_craft"], ensure_ascii=False)
            self.assertNotIn("should-never-echo", rendered)
            self.assertNotIn("api_key", snap["visual_craft"])
            self.assertTrue(snap["visual_craft"]["has_api_key"])
            resolved = resolve_visual_polish_model(store)
            self.assertEqual(resolved["source"], "override")
            self.assertEqual(resolved["override"], True)
            self.assertEqual(resolved["model"], "auto/kimi-k3.1-pro")
            self.assertNotIn("api_key", resolved)
            # Reload from disk keeps override.
            reloaded = ModelLibraryStore(Path(tmp) / "_model_library.json")
            self.assertEqual(resolve_visual_polish_model(reloaded)["model"], "auto/kimi-k3.1-pro")
            # Clear override returns to auto routing.
            cleared = store.update({"visual_craft": None})
            self.assertIsNone(cleared["visual_craft"])
            self.assertEqual(resolve_visual_polish_model(store)["source"], "auto")

        roster = Roster.defaults()
        self.assertEqual(len(roster.models()), 11)
        self.assertIsNone(roster.visual_craft)
        payload = roster.model_dump(mode="json")
        payload["visual_craft"] = {
            "adapter": "api", "provider": "magpie",
            "model": "auto/glm-5.4",
            "api_base": "http://127.0.0.1:3425/v1",
            "api_key": "secret-roster-key",
        }
        validated = Roster.model_validate(payload)
        self.assertEqual(len(validated.models()), 11)
        public = validated.public_settings()
        self.assertEqual(public["visual_craft"]["model"], "auto/glm-5.4")
        self.assertNotIn("api_key", public["visual_craft"])
        self.assertNotIn("secret-roster-key", json.dumps(public, ensure_ascii=False))
        resolved_roster = resolve_visual_polish_model(validated)
        self.assertEqual(resolved_roster["source"], "override")
        self.assertEqual(resolved_roster["model"], "auto/glm-5.4")

    def test_invalid_visual_craft_overrides_are_blocked(self) -> None:
        invalid_cases = [
            {"model": ""},
            {"model": "deepseek-v4-pro"},  # banned model
            {"adapter": "mock", "provider": "mock", "model": "x"},
            {"adapter": "api", "provider": "some-unknown-provider", "model": "y"},
            {"adapter": "api", "provider": "compatible", "model": "z"},
            {"adapter": "api", "provider": "openai", "model": "gpt", "api_base": "http://evil.example/v1"},
            {"adapter": "api", "provider": "openai", "model": "gpt", "api_key_env": "BAD-ENV"},
            {"adapter": "cli", "provider": "not-a-cli", "model": "m"},
        ]
        for raw in invalid_cases:
            report = validate_visual_craft_override(raw)
            self.assertFalse(report["ok"], raw)
            self.assertEqual(report["error_code"], "ERR_VISUAL_CRAFT_INVALID", raw)
            with self.assertRaises(PoolModeError):
                resolve_visual_polish_model(None, visual_craft=raw)
        # Roster rejects mock/empty/banned visual_craft at schema validation.
        payload = Roster.defaults().model_dump(mode="json")
        for bad_vc in (
            {"adapter": "mock", "provider": "mock", "model": ""},
            {"adapter": "api", "provider": "magpie", "model": ""},
            {"adapter": "api", "provider": "magpie", "model": "deepseek-v4-pro"},
        ):
            payload["visual_craft"] = bad_vc
            with self.assertRaises(Exception):
                Roster.model_validate(payload)

    def test_pool_entries_auto_route_high_aesthetic_tag_and_redact_key(self) -> None:
        entries = [
            {"model": "auto/deepseek-v4.1-flash", "provider": "magpie", "api_base": "http://127.0.0.1:3425/v1", "tags": ["fast", "code"], "probe_status": "ok"},
            {"model": "auto/glm-5.4", "provider": "magpie", "api_base": "http://127.0.0.1:3425/v1", "tags": ["fast", "art", "vision", "review"], "probe_status": "ok"},
            {"model": "auto/kimi-k3.1-pro", "provider": "magpie", "api_base": "http://127.0.0.1:3425/v1", "tags": ["architect", "code", "review"], "probe_status": "ok", "api_key": "pool-secret"},
            {"model": "auto/qwen3.8-max", "provider": "magpie", "api_base": "http://127.0.0.1:3425/v1", "tags": ["architect", "review"], "probe_status": "fail"},
        ]
        resolved = resolve_visual_polish_model(entries)
        self.assertEqual(resolved["source"], "auto")
        self.assertEqual(resolved["resolved_from_slot"], "pool")
        # glm-5.4 (art+vision+review = 6) beats kimi (architect+review = 5)
        self.assertEqual(resolved["model"], "auto/glm-5.4")
        self.assertNotIn("api_key", resolved)
        self.assertNotIn("pool-secret", json.dumps(resolved, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()

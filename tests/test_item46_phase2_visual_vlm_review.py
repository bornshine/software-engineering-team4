"""Item 46 Phase 2 定向回归测试：多模态 VLM 视觉评审、5 维 Rubric、P0/P1/P2 分级、
5 道防死循环硬护栏、1x1 PNG 视觉能力探针与 L3 多模态传输扩展。

全部离线 / 本地回环 mock HTTP 验证，严禁调用任何外部付费 LLM API。
"""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from types import SimpleNamespace
from unittest.mock import patch

import model_library
from execution_plane import total_merger as _tm_mod
from execution_plane.ai import Calls, Model
from execution_plane.total_merger import TotalMerger
from se_contracts import limits
from se_contracts.budget import BudgetGuard
from se_contracts.handoff import load_handoff_bundle
from se_contracts.level2_qa import (
    build_l2_review_messages,
    run_visual_vlm_review,
)
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    OrchestratorError,
    SessionState,
    TaskKind,
    TaskRecord,
    TechProfile,
)
from se_contracts.visual_checks import encode_png_rgba
from se_contracts.visual_review import (
    VISUAL_REVIEW_SCHEMA_VERSION,
    VISUAL_RUBRIC_DIMENSIONS,
    VisualReviewResult,
    build_visual_review_messages,
    evaluate_visual_review_gate,
    parse_visual_review_response,
    prepare_visual_frame_attachments,
)
from se_llm.http_client import (
    build_messages_http_request,
    get_cached_vision_capability,
    is_vision_marked_unsupported,
    is_vision_unsupported_error,
    mark_vision_capability,
    probe_vision_capability,
    reset_endpoint_param_caps,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_HANDOFF = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _make_sample_png(width: int = 32, height: int = 24, rgba_pixel: bytes = b"\x20\x60\x90\xff") -> bytes:
    return encode_png_rgba(width, height, rgba_pixel * (width * height))


def _make_capture_bundle(tmp_dir: Path, states: Optional[List[str]] = None) -> Dict[str, Any]:
    frames = []
    for idx, st in enumerate(states or ["ready", "playing", "terminal"]):
        p = tmp_dir / f"{idx + 1:02d}_{st}.png"
        pix = bytes((30 + idx * 40, 80 + idx * 20, 110, 255))
        p.write_bytes(_make_sample_png(64, 48, pix))
        frames.append(
            {
                "state": st,
                "path": str(p),
                "width": 64,
                "height": 48,
                "sha256": f"sha_{st}",
                "canvas_stats": {"non_bg_ratio": 0.25},
            }
        )
    return {
        "schema_version": "visual_capture/v1",
        "engine": "web-canvas-ts",
        "captured": True,
        "frames": frames,
        "viewport": {"width": 1280, "height": 720},
    }


class _LocalMockHttpServer:
    """Thread-safe local mock HTTP server for testing vision probe & multimodal transport."""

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
                rec = {
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                }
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

    def __enter__(self) -> "_LocalMockHttpServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class VisionProbeAndTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_probe_vision_200_caches_supported_and_reuses_cache(self) -> None:
        def _ok(_rec: Dict[str, Any]):
            return 200, {
                "choices": [{"message": {"content": '{"color": "GREEN"}'}, "finish_reason": "stop"}]
            }

        with _LocalMockHttpServer(_ok) as srv:
            r1 = probe_vision_capability(
                {"provider": "compatible", "api_base": srv.base_url, "api_key": "test-key"},
                "vision-model-a",
                timeout_sec=10.0,
            )
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["vision_supported"])
            self.assertFalse(r1["cached"])
            self.assertEqual(len(srv.requests), 1)
            user_content = srv.requests[0]["body"]["messages"][1]["content"]
            self.assertIsInstance(user_content, list)
            self.assertTrue(any(item.get("type") == "image_url" for item in user_content))
            image_url = next(item["image_url"]["url"] for item in user_content if item.get("type") == "image_url")
            self.assertTrue(image_url.startswith("data:image/png;base64,"))
            raw_png = base64.b64decode(image_url.split(",", 1)[1])
            self.assertGreaterEqual(len(raw_png), 64)
            self.assertTrue(raw_png.startswith(b"\x89PNG\r\n\x1a\n"))
            import struct as _struct
            width, height = _struct.unpack(">II", raw_png[16:24])
            self.assertEqual((width, height), (16, 16))
            self.assertTrue(get_cached_vision_capability("compatible", srv.base_url, "vision-model-a"))
            self.assertFalse(is_vision_marked_unsupported("compatible", srv.base_url, "vision-model-a"))

            # 第二次直接命中缓存，不再发 HTTP 请求
            r2 = probe_vision_capability(
                {"provider": "compatible", "api_base": srv.base_url, "api_key": "test-key"},
                "vision-model-a",
                timeout_sec=10.0,
            )
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["cached"])
            self.assertEqual(len(srv.requests), 1)

    def test_probe_vision_200_wrong_color_or_silent_ignore_caches_no_vision(self) -> None:
        """HTTP 200 silent proxy / wrong answer must NOT be accepted as vision-capable."""
        for answer in ("RED", "", "I cannot see the image at all.", "I am not sure"):
            def _responder(_rec: Dict[str, Any], _answer: str = answer):
                return 200, {
                    "choices": [{"message": {"content": _answer}, "finish_reason": "stop"}]
                }

            with _LocalMockHttpServer(_responder) as srv:
                model_name = f"silent-text-proxy-{abs(hash(answer)) % 9973}"
                r1 = probe_vision_capability(
                    {"provider": "compatible", "api_base": srv.base_url, "api_key": "test-key"},
                    model_name,
                    timeout_sec=10.0,
                )
                self.assertFalse(r1["ok"], answer)
                self.assertFalse(r1["vision_supported"], answer)
                self.assertEqual(r1["reason"], "vision_content_mismatch", answer)
                self.assertTrue(r1["detail"], answer)
                self.assertTrue(
                    is_vision_marked_unsupported("compatible", srv.base_url, model_name),
                    answer,
                )
                self.assertIs(
                    get_cached_vision_capability("compatible", srv.base_url, model_name),
                    False,
                )
                # 命中负能力缓存后不再重发请求
                r2 = probe_vision_capability(
                    {"provider": "compatible", "api_base": srv.base_url, "api_key": "test-key"},
                    model_name,
                )
                self.assertTrue(r2["cached"])
                self.assertFalse(r2["vision_supported"])
                self.assertEqual(len(srv.requests), 1)

    def test_probe_vision_400_unsupported_caches_no_vision(self) -> None:
        def _reject(_rec: Dict[str, Any]):
            return 400, {"error": {"message": "This model does not support image_url inputs."}}

        with _LocalMockHttpServer(_reject) as srv:
            r1 = probe_vision_capability(
                {"provider": "compatible", "api_base": srv.base_url, "api_key": "test-key"},
                "text-only-model",
                timeout_sec=10.0,
            )
            self.assertFalse(r1["ok"])
            self.assertFalse(r1["vision_supported"])
            self.assertEqual(r1["reason"], "vision_unsupported")
            self.assertTrue(is_vision_marked_unsupported("compatible", srv.base_url, "text-only-model"))
            self.assertIs(get_cached_vision_capability("compatible", srv.base_url, "text-only-model"), False)

            # 命中负能力缓存不再重发
            r2 = probe_vision_capability(
                {"provider": "compatible", "api_base": srv.base_url, "api_key": "test-key"},
                "text-only-model",
            )
            self.assertTrue(r2["cached"])
            self.assertFalse(r2["vision_supported"])
            self.assertEqual(len(srv.requests), 1)

    def test_probe_vision_500_does_not_poison_no_vision_cache(self) -> None:
        def _err(_rec: Dict[str, Any]):
            return 503, {"error": {"message": "service temporarily overloaded"}}

        with _LocalMockHttpServer(_err) as srv:
            r1 = probe_vision_capability(
                {"provider": "compatible", "api_base": srv.base_url, "api_key": "test-key"},
                "transient-model",
            )
            self.assertFalse(r1["ok"])
            self.assertIsNone(r1["vision_supported"])
            self.assertFalse(is_vision_marked_unsupported("compatible", srv.base_url, "transient-model"))
            self.assertIsNone(get_cached_vision_capability("compatible", srv.base_url, "transient-model"))

    def test_multimodal_protocol_adapters_openai_google_anthropic(self) -> None:
        b64 = base64.b64encode(_make_sample_png(8, 8)).decode("ascii")
        messages = [
            {"role": "system", "content": "Review image"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            },
        ]
        req_oai, proto_oai = build_messages_http_request(
            provider="openai", model="gpt-4o", api_key="k", messages=messages
        )
        self.assertEqual(proto_oai, "openai_compat")
        body_oai = json.loads(req_oai.data)
        self.assertEqual(body_oai["messages"][1]["content"][1]["type"], "image_url")

        req_g, proto_g = build_messages_http_request(
            provider="google", model="gemini-2.5-pro", api_key="k", messages=messages
        )
        self.assertEqual(proto_g, "google_native")
        body_g = json.loads(req_g.data)
        parts = body_g["contents"][0]["parts"]
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/png")

        req_a, proto_a = build_messages_http_request(
            provider="anthropic", model="claude-sonnet", api_key="k", messages=messages
        )
        self.assertEqual(proto_a, "anthropic_native")
        body_a = json.loads(req_a.data)
        blocks = body_a["messages"][0]["content"]
        self.assertEqual(blocks[1]["type"], "image")
        self.assertEqual(blocks[1]["source"]["media_type"], "image/png")

    def test_is_vision_unsupported_error_precision(self) -> None:
        self.assertTrue(is_vision_unsupported_error(400, "Model does not support image_url content"))
        self.assertTrue(is_vision_unsupported_error(422, "content must be a string, got list"))
        self.assertFalse(is_vision_unsupported_error(400, "max_tokens must be <= 4096"))
        self.assertFalse(is_vision_unsupported_error(500, "does not support image_url"))
        self.assertFalse(is_vision_unsupported_error(429, "rate limit exceeded"))

    def test_execution_ai_call_api_multimodal_and_text_compat(self) -> None:
        def _responder(_rec: Dict[str, Any]):
            return 200, {
                "choices": [{"message": {"content": '{"passed":true,"reason":"ok"}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        with _LocalMockHttpServer(_responder) as srv:
            calls = Calls(guard=BudgetGuard())
            spec = Model(
                adapter="api",
                provider="compatible",
                model="vision-reviewer-1",
                api_base=srv.base_url,
                api_key="test-key",
                stream=False,
                max_attempts=1,
            )
            # 1) 无图纯文本路径向后兼容
            out_text = calls._call_api(spec, "sys", {"k": "v"}, attempts=1)
            self.assertTrue(out_text["passed"])
            self.assertIsInstance(srv.requests[0]["body"]["messages"][1]["content"], str)

            # 2) 带 image_attachments 的多模态路径
            b64 = base64.b64encode(_make_sample_png(8, 8)).decode("ascii")
            out_mm = calls._call_api(
                spec,
                "sys",
                {"k": "v"},
                attempts=1,
                image_attachments=[{"data_url": f"data:image/png;base64,{b64}"}],
            )
            self.assertTrue(out_mm["passed"])
            mm_content = srv.requests[1]["body"]["messages"][1]["content"]
            self.assertIsInstance(mm_content, list)
            self.assertEqual(mm_content[0]["type"], "text")
            self.assertEqual(mm_content[1]["type"], "image_url")

    def test_model_library_pick_vision_capable_fallback(self) -> None:
        mark_vision_capability("magpie", "http://127.0.0.1:3425/v1", "auto/text-only", supported=False)
        mark_vision_capability("magpie", "http://127.0.0.1:3425/v1", "auto/qwen4-max", supported=True)
        pool = [
            {
                "id": "magpie::auto/text-only",
                "adapter": "api",
                "provider": "magpie",
                "model": "auto/text-only",
                "api_base": "http://127.0.0.1:3425/v1",
                "enabled": True,
                "available": True,
                "probe_status": "ok",
            },
            {
                "id": "magpie::auto/glm-5.4",
                "adapter": "api",
                "provider": "magpie",
                "model": "auto/glm-5.4",
                "api_base": "http://127.0.0.1:3425/v1",
                "enabled": True,
                "available": True,
                "probe_status": "ok",
            },
            {
                "id": "magpie::auto/qwen4-max",
                "adapter": "api",
                "provider": "magpie",
                "model": "auto/qwen4-max",
                "api_base": "http://127.0.0.1:3425/v1",
                "enabled": True,
                "available": True,
                "probe_status": "ok",
            },
        ]
        picked = model_library.pick_vision_capable_fallback(
            pool,
            exclude_models=("auto/glm-5.4",),
            exclude_families=("glm",),
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked["model"], "auto/qwen4-max")


class VisualReviewRubricAndGuardrailsTests(unittest.TestCase):
    def test_rubric_parsing_and_p0_auto_downgrade_on_missing_frame_or_bbox(self) -> None:
        raw = {
            "schema_version": VISUAL_REVIEW_SCHEMA_VERSION,
            "verdict": "REWORK_REQUIRED",
            "scores": {
                "layout_hierarchy": 4,
                "occlusion_and_clipping": 2,
                "theme_and_palette_coherence": 4,
                "readability_and_legibility": 5,
                "feedback_and_polish": 4,
            },
            "defects": [
                {
                    "severity": "P0_BLOCKER",
                    "dimension": "occlusion_and_clipping",
                    "frame": "01_ready",
                    "region_bbox_norm": [0.15, 0.2, 0.85, 0.8],
                    "issue": "拉伸变形的遮挡图形覆盖主舞台",
                    "target_file_hint": "game/src/modules/renderer.js",
                    "concrete_fix": "停止全屏拉伸 overlay 精灵",
                },
                {
                    # 缺 bbox 的笼统抱怨：必须自动降级为 P2_ADVISORY
                    "severity": "P0_BLOCKER",
                    "dimension": "theme_and_palette_coherence",
                    "frame": "01_ready",
                    "region_bbox_norm": None,
                    "issue": "整体感觉不够高级",
                    "concrete_fix": "更美观一点",
                },
                {
                    # 非法 bbox（x1 >= x2）的 P0：必须自动降级为 P2_ADVISORY
                    "severity": "P0_BLOCKER",
                    "dimension": "layout_hierarchy",
                    "frame": "02_playing",
                    "region_bbox_norm": [0.8, 0.2, 0.3, 0.9],
                    "issue": "布局略显空旷",
                    "concrete_fix": "调整留白",
                },
                {
                    # 不存在的 frame 名：必须自动降级为 P2_ADVISORY
                    "severity": "P0_BLOCKER",
                    "dimension": "feedback_and_polish",
                    "frame": "99_nonexistent",
                    "region_bbox_norm": [0.1, 0.1, 0.5, 0.5],
                    "issue": "未知帧抱怨",
                    "concrete_fix": "修复",
                },
            ],
            "summary": "发现 1 项真实遮挡和 3 项笼统建议。",
        }
        parsed = parse_visual_review_response(
            raw,
            valid_frames=["01_ready", "02_playing", "03_terminal"],
            reviewer_model="vlm-test",
        )
        self.assertEqual(set(parsed.scores.keys()), set(VISUAL_RUBRIC_DIMENSIONS))
        self.assertEqual(parsed.p0_count, 1)
        self.assertEqual(parsed.p2_count, 3)
        self.assertEqual(parsed.downgraded_p0_count, 3)
        self.assertEqual(parsed.verdict, "REWORK_REQUIRED")
        downgraded = [d for d in parsed.defects if d.downgraded_from_p0_reason]
        self.assertEqual(len(downgraded), 3)
        self.assertTrue(all(d.severity == "P2_ADVISORY" for d in downgraded))

    def test_vague_p0_only_auto_downgrades_to_pass(self) -> None:
        raw = {
            "verdict": "REWORK_REQUIRED",
            "scores": {dim: 4 for dim in VISUAL_RUBRIC_DIMENSIONS},
            "defects": [
                {
                    "severity": "P0_BLOCKER",
                    "dimension": "theme_and_palette_coherence",
                    "frame": "",
                    "region_bbox_norm": [],
                    "issue": "主观觉得配色可以再优雅一点",
                    "concrete_fix": "调色",
                }
            ],
        }
        parsed = parse_visual_review_response(raw, valid_frames=["01_ready"])
        self.assertEqual(parsed.p0_count, 0)
        self.assertEqual(parsed.p2_count, 1)
        self.assertEqual(parsed.downgraded_p0_count, 1)
        self.assertEqual(parsed.verdict, "PASS")
        gate = evaluate_visual_review_gate(parsed, visual_round=0, l1_passed=True)
        self.assertEqual(gate.action, "pass")
        self.assertFalse(gate.blocking)

    def test_five_guardrails_rework_convergence_budget_and_p2(self) -> None:
        def _make_review(p0: int, score: float, p1: int = 0, p2: int = 0) -> VisualReviewResult:
            defects = []
            for idx in range(p0):
                defects.append(
                    {
                        "severity": "P0_BLOCKER",
                        "dimension": "occlusion_and_clipping",
                        "frame": "01_ready",
                        "region_bbox_norm": [0.1, 0.1, 0.5, 0.5],
                        "issue": f"p0_{idx}",
                        "concrete_fix": "fix",
                    }
                )
            for idx in range(p1):
                defects.append(
                    {
                        "severity": "P1_MAJOR",
                        "dimension": "feedback_and_polish",
                        "frame": "02_playing",
                        "region_bbox_norm": [0.2, 0.2, 0.4, 0.4],
                        "issue": f"p1_{idx}",
                        "concrete_fix": "polish",
                    }
                )
            for idx in range(p2):
                defects.append(
                    {
                        "severity": "P2_ADVISORY",
                        "dimension": "theme_and_palette_coherence",
                        "frame": "01_ready",
                        "issue": f"p2_{idx}",
                        "concrete_fix": "tune",
                    }
                )
            return parse_visual_review_response(
                {
                    "scores": {dim: score for dim in VISUAL_RUBRIC_DIMENSIONS},
                    "defects": defects,
                },
                valid_frames=["01_ready", "02_playing"],
            )

        # 1) 首轮 P0 → 阻断返工（rework）
        r0 = _make_review(p0=2, score=2.6)
        g0 = evaluate_visual_review_gate(r0, visual_round=0, previous_rounds=[], l1_passed=True)
        self.assertEqual(g0.action, "rework")
        self.assertTrue(g0.blocking)
        self.assertFalse(g0.disposition_required)
        self.assertEqual(g0.reason, "visual_vlm_p0_blocker")

        # 2) 第 2 轮 P0 未降（仍 2）且均分提升 < 0.3（2.6 -> 2.8 = +0.2）→ 单调收敛熔断
        r1_stall = _make_review(p0=2, score=2.8)
        g1_stall = evaluate_visual_review_gate(
            r1_stall, visual_round=1, previous_rounds=[r0], l1_passed=True
        )
        self.assertEqual(g1_stall.action, "human_disposition")
        self.assertTrue(g1_stall.blocking)
        self.assertTrue(g1_stall.disposition_required)
        self.assertEqual(g1_stall.reason, "visual_non_converging")

        # 3) 第 2 轮 P0 下降（2 -> 1）→ 允许继续返工
        r1_improve = _make_review(p0=1, score=3.2)
        g1_improve = evaluate_visual_review_gate(
            r1_improve, visual_round=1, previous_rounds=[r0], l1_passed=True
        )
        self.assertEqual(g1_improve.action, "rework")
        self.assertTrue(g1_improve.blocking)
        self.assertFalse(g1_improve.disposition_required)

        # 4) 达到上限 visual_round == 2（max_polish_rounds=2）仍有 P0（哪怕 P0 下降）→ 转人工裁决
        r2_still_p0 = _make_review(p0=1, score=3.9)
        g2 = evaluate_visual_review_gate(
            r2_still_p0, visual_round=2, previous_rounds=[r0, r1_improve], l1_passed=True
        )
        self.assertEqual(g2.action, "human_disposition")
        self.assertTrue(g2.blocking)
        self.assertTrue(g2.disposition_required)
        self.assertEqual(g2.reason, "visual_polish_budget_exhausted")

        # 5) P0==0 仅 P2 → 永不阻断放行
        r_p2 = _make_review(p0=0, score=4.2, p2=3)
        g_p2 = evaluate_visual_review_gate(r_p2, visual_round=0, l1_passed=True)
        self.assertEqual(g_p2.action, "pass")
        self.assertFalse(g_p2.blocking)

        # 6) P0==0 仅 P1：首轮 optional_polish（默认不死拦），次轮自动 pass
        r_p1 = _make_review(p0=0, score=3.8, p1=1)
        g_p1_r0 = evaluate_visual_review_gate(r_p1, visual_round=0, l1_passed=True)
        self.assertEqual(g_p1_r0.action, "optional_polish")
        self.assertFalse(g_p1_r0.blocking)
        g_p1_r1 = evaluate_visual_review_gate(r_p1, visual_round=1, l1_passed=True)
        self.assertEqual(g_p1_r1.action, "pass")
        self.assertFalse(g_p1_r1.blocking)

    def test_prepare_attachments_and_messages_with_valid_pngs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bundle = _make_capture_bundle(Path(td))
            atts = prepare_visual_frame_attachments(bundle)
            self.assertEqual(len(atts), 3)
            self.assertEqual(atts[0]["label"], "01_ready")
            self.assertTrue(atts[0]["data_url"].startswith("data:image/png;base64,"))
            msgs = build_visual_review_messages(
                atts,
                visual_style_contract={"render_mode": "procedural_vector", "palette_tokens": {"page_bg": "#F2EFE8"}},
                l1_report={"captured": True, "passed": True, "failed_checks": []},
            )
            self.assertEqual(len(msgs), 2)
            self.assertIsInstance(msgs[1]["content"], list)
            image_parts = [p for p in msgs[1]["content"] if p.get("type") == "image_url"]
            self.assertEqual(len(image_parts), 3)


class Level2QaVisualReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_build_l2_review_messages_extra_image_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f = root / "game" / "src" / "main.js"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("export const ok = true;\n", encoding="utf-8")
            task = TaskRecord(
                task_id="QA-FINAL",
                title="终检",
                kind=TaskKind.QA_FINAL,
                dev_stage="DEV_STAGE_4",
                role="ROLE_QA_INTEG",
            )
            l1 = Level1Report(passed=True, check_records=[], details={"changed_files": ["game/src/main.js"]})
            ctx = {"requirement": {}, "acceptance_criteria": [{"ac_id": "QA-AC1", "text": "ok"}]}

            # 无 extra_image_attachments：纯文本 user content（零变化）
            msgs_plain = build_l2_review_messages(
                task, ctx, l1, root, ["game/src/main.js"], vision_enabled=True
            )
            self.assertIsInstance(msgs_plain[1]["content"], str)

            # 带 extra_image_attachments：多模态 content 含 image_url 与 runtime_visual_frames 元数据
            b64 = base64.b64encode(_make_sample_png(16, 16)).decode("ascii")
            msgs_mm = build_l2_review_messages(
                task,
                ctx,
                l1,
                root,
                ["game/src/main.js"],
                vision_enabled=True,
                extra_image_attachments=[
                    {
                        "label": "01_ready",
                        "state": "ready",
                        "width": 16,
                        "height": 16,
                        "data_url": f"data:image/png;base64,{b64}",
                    }
                ],
            )
            self.assertIsInstance(msgs_mm[1]["content"], list)
            self.assertEqual(msgs_mm[1]["content"][1]["type"], "image_url")
            payload = json.loads(msgs_mm[1]["content"][0]["text"])
            self.assertEqual(payload["runtime_visual_frames"][0]["label"], "01_ready")

    def test_run_visual_vlm_review_no_vision_400_caches_and_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bundle = _make_capture_bundle(Path(td), ["ready", "playing"])

            def _responder(rec: Dict[str, Any]):
                model = rec["body"].get("model")
                if model == "text-only-primary":
                    return 400, {"error": {"message": "image_url is not supported by text-only-primary"}}
                return 200, {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "schema_version": VISUAL_REVIEW_SCHEMA_VERSION,
                                        "verdict": "PASS",
                                        "scores": {dim: 4 for dim in VISUAL_RUBRIC_DIMENSIONS},
                                        "defects": [],
                                        "summary": "画面清晰协调。",
                                    },
                                    ensure_ascii=False,
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }

            with _LocalMockHttpServer(_responder) as srv:
                res = run_visual_vlm_review(
                    bundle,
                    qa_config={
                        "provider": "compatible",
                        "api_base": srv.base_url,
                        "api_key": "test-key",
                        "model": "text-only-primary",
                        "fallback_model": "vision-fallback-ok",
                    },
                )
                self.assertEqual(res.visual_vlm_status, "REVIEWED")
                self.assertEqual(res.reviewer_model, "vision-fallback-ok")
                self.assertEqual(res.verdict, "PASS")
                self.assertTrue(is_vision_marked_unsupported("compatible", srv.base_url, "text-only-primary"))
                self.assertTrue(get_cached_vision_capability("compatible", srv.base_url, "vision-fallback-ok"))
                self.assertEqual(len(srv.requests), 2)

    def test_run_visual_vlm_review_all_no_vision_returns_no_verdict_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bundle = _make_capture_bundle(Path(td), ["ready"])

            def _reject_all(_rec: Dict[str, Any]):
                return 400, {"error": {"message": "Model does not support vision / image inputs"}}

            with _LocalMockHttpServer(_reject_all) as srv:
                res = run_visual_vlm_review(
                    bundle,
                    qa_config={
                        "provider": "compatible",
                        "api_base": srv.base_url,
                        "api_key": "test-key",
                        "model": "text-only-1",
                        "fallback_model": "text-only-2",
                    },
                )
                self.assertEqual(res.visual_vlm_status, "NO_VERDICT_UNAVAILABLE")
                self.assertEqual(res.verdict, "NO_VERDICT")
                self.assertTrue(res.human_spot_check_recommended)
                self.assertTrue(is_vision_marked_unsupported("compatible", srv.base_url, "text-only-1"))
                self.assertTrue(is_vision_marked_unsupported("compatible", srv.base_url, "text-only-2"))
                self.assertEqual(len(srv.requests), 2)

                # 再次调用时两个模型均已缓存 no_vision，0 次 HTTP 请求直接降级
                res2 = run_visual_vlm_review(
                    bundle,
                    qa_config={
                        "provider": "compatible",
                        "api_base": srv.base_url,
                        "api_key": "test-key",
                        "model": "text-only-1",
                        "fallback_model": "text-only-2",
                    },
                )
                self.assertEqual(res2.visual_vlm_status, "NO_VERDICT_UNAVAILABLE")
                self.assertEqual(len(srv.requests), 2)


class QaFinalVisualVlmIntegrationTests(unittest.TestCase):
    """Verify QA-FINAL merger wiring: L1-fail skips VLM, VLM P0 blocks, P2 passes, mock/legacy safe."""

    def setUp(self) -> None:
        reset_endpoint_param_caps()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.merger = TotalMerger(self.root / "state")
        self.bundle = load_handoff_bundle(FIXTURE_HANDOFF)

    def tearDown(self) -> None:
        reset_endpoint_param_caps()
        self._tmp.cleanup()

    def _run_qa_final_scenario(
        self,
        *,
        l1_visual_passed: bool,
        explicit_contract: bool = True,
        legacy_plan: bool = False,
        is_mock: bool = False,
        vlm_stub=None,
    ):
        proj = "proj-vis-p2"
        spec = "v1.0.0"
        # 初始化一个干净总仓与待审状态
        git = self.merger._git(proj, spec)
        git.ensure_initialized(proj, spec)
        repo = git.repo_dir
        (repo / "game" / "src").mkdir(parents=True, exist_ok=True)
        (repo / "game" / "index.html").write_text(
            '<!doctype html><html><body><button data-testid="game-start">Start</button>'
            '<output data-testid="game-state" data-game-state="ready">ready</output>'
            '<script type="module" src="./src/main.js"></script></body></html>\n',
            encoding="utf-8",
        )
        (repo / "game" / "src" / "main.js").write_text("export const ready = true;\n", encoding="utf-8")
        git.commit_all("seed game", task_id="SEED")
        head_commit = _tm_mod.clean_head(git)
        head_tree = _tm_mod.head_tree(git, head_commit)
        self.merger.store.ensure_integration(proj, spec, str(repo), state="READY_FOR_QA_FINAL")
        self.merger.store.update_integration(
            proj,
            spec,
            state="READY_FOR_QA_FINAL",
            head_commit=head_commit,
            head_tree=head_tree,
            expected_groups=[],
            completion={
                "mode": "declared",
                "by": "test",
                "at": "2027-01-02T00:00:00Z",
                "rework_generation": 0,
            },
        )

        # 构造伪视觉采集报告（含真实临时 PNG）
        def _fake_collect(checkout, bund, engine, output_dir, release_contract=None):
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            bundle_data = _make_capture_bundle(out, ["ready", "playing"])
            bp = out / "visual_capture_bundle.json"
            bp.write_text(json.dumps(bundle_data), encoding="utf-8")
            return {
                "schema_version": "visual_l1_report/v1",
                "enabled": True,
                "explicit_contract": explicit_contract,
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

        qa_cfg = (
            {"mode": "mock", "adapter": "mock", "model": "mock-qa"}
            if is_mock
            else {
                "mode": "api",
                "adapter": "api",
                "provider": "compatible",
                "model": "vlm-qa-real",
                "api_base": "http://127.0.0.1:9/v1",
                "api_key": "k",
            }
        )
        vlm_calls: List[Any] = []

        def _vlm_spy(*args, **kwargs):
            vlm_calls.append((args, kwargs))
            if vlm_stub is not None:
                return vlm_stub(*args, **kwargs)
            return parse_visual_review_response(
                {
                    "verdict": "PASS",
                    "scores": {dim: 5 for dim in VISUAL_RUBRIC_DIMENSIONS},
                    "defects": [],
                },
                valid_frames=["01_ready", "02_playing"],
                reviewer_model="vlm-qa-real",
            )

        with (
            patch.object(self.merger, "_raise_if_blocked", return_value=None),
            patch.object(self.merger, "_frozen_scenarios", return_value=None),
            patch.object(self.merger, "_release_contract", return_value=None),
            patch.object(self.merger, "_qa_config", return_value=qa_cfg),
            patch.object(
                self.merger,
                "_acceptance_evidence",
                return_value={"legacy_plan": legacy_plan, "acceptance_basis_valid": True},
            ),
            patch.object(
                self.merger,
                "_release_gate",
                return_value=(SimpleNamespace(engine="web-canvas-ts", visual_style_contract=None), {"ok": True}),
            ),
            patch.object(self.merger, "_collect_visual_report", side_effect=_fake_collect),
            patch.object(self.merger, "_vision_fallback_candidates", return_value=[]),
            patch.object(_tm_mod, "run_release_entry", return_value=("html", [{"case": "c1", "outcome": "win"}])),
            patch.object(
                self.merger._manager,
                "run_build_and_smoke",
                return_value=(
                    True,
                    SimpleNamespace(
                        check_id="INTEG.BUILD.SMOKE",
                        result="PASS",
                        run_mode="REAL",
                        model_dump=lambda mode="json": {
                            "check_id": "INTEG.BUILD.SMOKE",
                            "result": "PASS",
                            "run_mode": "REAL",
                        },
                    ),
                    "ok.log",
                ),
            ),
            patch.object(
                _tm_mod,
                "run_level1_checks",
                return_value=Level1Report(passed=True, check_records=[], details={}),
            ),
            patch.object(
                _tm_mod,
                "run_level2_qa",
                return_value=Level2Report(
                    decision="PASS",
                    reviewer_model="mock-qa" if is_mock else "real-code-qa",
                    findings=[],
                    notes="code ok",
                ),
            ),
            patch.object(_tm_mod, "run_visual_vlm_review", side_effect=_vlm_spy),
        ):
            sess = SessionState(
                project_id=proj,
                spec_version=spec,
                canonical_sha256=self.bundle.manifest.canonical_sha256,
                scope_tier=self.bundle.manifest.scope_tier,
                handoff_dir=str(FIXTURE_HANDOFF),
                tech_profile=TechProfile(
                    engine_plugin_id="web-canvas-ts",
                    engine_selection_source="human_gate_g1",
                ),
            )
            report = self.merger.run_qa_final(
                proj,
                spec,
                triggered_by="test",
                session=sess,
                bundle=self.bundle,
            )
        return report, vlm_calls

    def test_l1_visual_failure_skips_vlm_and_blocks(self) -> None:
        report, vlm_calls = self._run_qa_final_scenario(l1_visual_passed=False)
        self.assertEqual(len(vlm_calls), 0, "L1 视觉失败时必须跳过 VLM 调用以省钱")
        self.assertFalse(report.passed)
        self.assertTrue(any(r.startswith("visual_l1_checks_failed:") for r in report.blocking_reasons))
        self.assertEqual(report.visual_report["visual_vlm_status"], "SKIPPED_L1_FAILED")

    def test_l1_pass_vlm_p0_blocks_and_writes_guidance(self) -> None:
        def _p0_stub(*_args, **_kwargs):
            return parse_visual_review_response(
                {
                    "verdict": "REWORK_REQUIRED",
                    "scores": {dim: 2 for dim in VISUAL_RUBRIC_DIMENSIONS},
                    "defects": [
                        {
                            "severity": "P0_BLOCKER",
                            "dimension": "occlusion_and_clipping",
                            "frame": "01_ready",
                            "region_bbox_norm": [0.2, 0.2, 0.8, 0.7],
                            "issue": "遮挡判定区",
                            "target_file_hint": "game/src/modules/renderer.js",
                            "concrete_fix": "修复图层层级",
                        }
                    ],
                },
                valid_frames=["01_ready", "02_playing"],
                reviewer_model="vlm-qa-real",
            )

        report, vlm_calls = self._run_qa_final_scenario(l1_visual_passed=True, vlm_stub=_p0_stub)
        self.assertEqual(len(vlm_calls), 1)
        self.assertFalse(report.passed)
        self.assertIn("visual_vlm_p0_blocker", report.blocking_reasons)
        self.assertEqual(report.visual_report["visual_vlm_status"], "REVIEWED")
        self.assertEqual(len(report.visual_report["visual_rework_guidance"]), 1)
        self.assertEqual(
            report.visual_report["visual_rework_guidance"][0]["region_bbox_norm"],
            [0.2, 0.2, 0.8, 0.7],
        )

    def test_l1_pass_vlm_p2_only_does_not_block_qa_final(self) -> None:
        def _p2_stub(*_args, **_kwargs):
            return parse_visual_review_response(
                {
                    "verdict": "PASS",
                    "scores": {dim: 4.5 for dim in VISUAL_RUBRIC_DIMENSIONS},
                    "defects": [
                        {
                            "severity": "P2_ADVISORY",
                            "dimension": "theme_and_palette_coherence",
                            "frame": "01_ready",
                            "issue": "边框线条可以更柔和",
                            "concrete_fix": "微调透明度",
                        }
                    ],
                },
                valid_frames=["01_ready", "02_playing"],
                reviewer_model="vlm-qa-real",
            )

        report, vlm_calls = self._run_qa_final_scenario(l1_visual_passed=True, vlm_stub=_p2_stub)
        self.assertEqual(len(vlm_calls), 1)
        self.assertTrue(report.passed, report.blocking_reasons)
        self.assertEqual(report.visual_report["visual_gate_decision"]["action"], "pass")

    def test_mock_and_legacy_plan_skip_vlm_zero_regression(self) -> None:
        rep_mock, calls_mock = self._run_qa_final_scenario(l1_visual_passed=True, is_mock=True)
        self.assertEqual(len(calls_mock), 0)
        self.assertTrue(rep_mock.passed)

        rep_legacy, calls_legacy = self._run_qa_final_scenario(
            l1_visual_passed=True, explicit_contract=False, legacy_plan=True
        )
        self.assertEqual(len(calls_legacy), 0)
        self.assertTrue(rep_legacy.passed)

    def test_vlm_non_converging_second_round_triggers_human_disposition(self) -> None:
        def _same_p0_stub(*_args, **_kwargs):
            return parse_visual_review_response(
                {
                    "verdict": "REWORK_REQUIRED",
                    "scores": {dim: 2.1 for dim in VISUAL_RUBRIC_DIMENSIONS},
                    "defects": [
                        {
                            "severity": "P0_BLOCKER",
                            "dimension": "occlusion_and_clipping",
                            "frame": "01_ready",
                            "region_bbox_norm": [0.1, 0.1, 0.5, 0.5],
                            "issue": "按钮仍重叠",
                            "concrete_fix": "分离布局",
                        }
                    ],
                },
                valid_frames=["01_ready", "02_playing"],
                reviewer_model="vlm-qa-real",
            )

        # 第 1 轮：P0 阻断并记录历史，尚未触发人工裁决
        rep1, _ = self._run_qa_final_scenario(l1_visual_passed=True, vlm_stub=_same_p0_stub)
        self.assertFalse(rep1.passed)
        self.assertEqual(rep1.visual_report["visual_gate_decision"]["action"], "rework")
        self.assertFalse(rep1.visual_report["visual_disposition_required"])

        # 第 2 轮：P0 未降且均分增幅 < 0.3 -> 单调收敛熔断，标记人工裁决
        rep2, _ = self._run_qa_final_scenario(l1_visual_passed=True, vlm_stub=_same_p0_stub)
        self.assertFalse(rep2.passed)
        self.assertEqual(rep2.visual_report["visual_gate_decision"]["action"], "human_disposition")
        self.assertEqual(rep2.visual_report["visual_gate_decision"]["reason"], "visual_non_converging")
        self.assertTrue(rep2.visual_report["visual_disposition_required"])
        self.assertEqual(rep2.visual_report["disposition_hint"], "WAITING_DISPOSITION")
        self.assertIn("visual_non_converging", rep2.blocking_reasons)
        self.assertTrue(any("visual_disposition_required:" in n for n in rep2.verification_notes))


if __name__ == "__main__":
    unittest.main()

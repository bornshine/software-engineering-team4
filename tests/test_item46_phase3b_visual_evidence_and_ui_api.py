"""Item 46 Phase 3B backend tests:
1. Controlled persistence of visual evidence PNGs into ``<state_root>/<pid>/evidence/visual/``
   with safe relative ``evidence_filename`` and zero absolute disk path leakage in projections.
2. Safe read-only ``GET /api/projects/<pid>/visual-evidence/<filename>`` (direct L3 and
   Studio ``/execution/...`` proxy), including Content-Type / nosniff / Cache-Control,
   oversize rejection (413), missing file (404), and strict path-traversal rejection.
3. Studio & ModelLibrary ``visual_craft`` optional override read/write/clear APIs:
   top-level 5-slot structure stays unchanged, secret-free echo (never leaks api_key),
   auto-resolution hint present, and fail-closed HTTP 400 on invalid models.
"""

from __future__ import annotations

import http.client
import json
import os
import struct
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from execution_plane.total_merger import TotalMerger
from orchestrator.engine import OrchestratorEngine
from se_contracts import limits as _limits
from se_contracts.integration import QaFinalReport
from studio.server import StudioHTTPServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_png_bytes(width: int = 8, height: int = 8, rgb: tuple[int, int, int] = (20, 180, 90)) -> bytes:
    """Minimal valid RGB PNG generated using stdlib only."""
    r, g, b = rgb
    row = b"\x00" + bytes([r, g, b]) * width
    raw = row * height

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        headers = {"Origin": f"http://127.0.0.1:{port}"}
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, data
    finally:
        conn.close()


class VisualEvidencePersistenceAndProjectionTests(unittest.TestCase):
    """Verify bounded persistence to evidence/visual/ and secret/path-free summary projection."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.merger = TotalMerger(self.root / "exec_state")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_persist_frames_and_before_after_without_leaking_abs_paths(self) -> None:
        pid = "proj-vis-p3b"
        src_dir = self.root / "temp_capture"
        src_dir.mkdir(parents=True, exist_ok=True)
        p_ready = src_dir / "01_ready.png"
        p_play = src_dir / "02_playing.png"
        p_after = src_dir / "02_playing_polished.png"
        p_bad = src_dir / "script.py"
        p_ready.write_bytes(_make_png_bytes(8, 8, (10, 20, 30)))
        p_play.write_bytes(_make_png_bytes(8, 8, (40, 50, 60)))
        p_after.write_bytes(_make_png_bytes(8, 8, (70, 200, 90)))
        p_bad.write_text("print('nope')", encoding="utf-8")

        report_data = {
            "schema_version": "visual_l1_report/v1",
            "enabled": True,
            "explicit_contract": True,
            "engine": "web-canvas-ts",
            "captured": True,
            "passed": True,
            "failed_checks": [],
            "capture_bundle_path": str(src_dir / "visual_capture_bundle.json"),
            "frames": [
                {"state": "ready", "path": str(p_ready), "width": 1280, "height": 720, "sha256": "a" * 64},
                {"state": "playing", "path": str(p_after), "width": 1280, "height": 720, "sha256": "b" * 64},
                {"state": "invalid_ext", "path": str(p_bad), "width": 100, "height": 100},
            ],
            "checks": {
                "check_records": [
                    {"check_id": "VIS.NON_BLANK", "result": "PASS", "detail": "ok"},
                    {"check_id": "VIS.CONTRAST_WCAG", "result": "PASS", "detail": "ok"},
                ]
            },
            "visual_vlm_status": "REVIEWED",
            "visual_vlm_review": {
                "visual_vlm_status": "REVIEWED",
                "verdict": "REWORK_REQUIRED",
                "reviewer_model": "test-vlm",
                "mean_score": 3.4,
                "scores": {"layout_hierarchy": 3.0, "occlusion_and_clipping": 2.0},
                "p0_count": 1,
                "p1_count": 1,
                "p2_count": 0,
                "summary": "按钮重叠",
                "defects": [
                    {
                        "severity": "P0_BLOCKER",
                        "dimension": "occlusion_and_clipping",
                        "frame": "02_playing",
                        "region_bbox_norm": [0.24, 0.20, 0.75, 0.78],
                        "issue": "遮挡判定区",
                        "target_file_hint": "game/src/modules/renderer.js",
                        "concrete_fix": "分离按钮与画布层",
                    }
                ],
            },
            "visual_gate_decision": {
                "action": "human_disposition",
                "blocking": True,
                "reason": "visual_non_converging",
                "disposition_required": True,
                "p0_count": 1,
                "p1_count": 1,
                "p2_count": 0,
                "mean_score": 3.4,
                "visual_round": 2,
            },
            "visual_disposition_required": True,
            "disposition_hint": "WAITING_DISPOSITION",
            "before_after_frames": {
                "before": [{"state": "playing", "path": str(p_play), "width": 1280, "height": 720}],
                "after": [{"state": "playing", "path": str(p_after), "width": 1280, "height": 720}],
                "baseline_restored": False,
                "selected_after": "accepted",
            },
        }

        persisted = self.merger._persist_visual_evidence_frames(pid, report_data, tag="r0_abc123")
        assert persisted is not None
        vis_dir = self.root / "exec_state" / pid / "evidence" / "visual"
        self.assertTrue(vis_dir.is_dir())

        # p_ready, p_after, p_play persisted (p_after deduplicated between frames & after); p_bad rejected
        ev_files = persisted.get("evidence_files") or []
        self.assertEqual(len(ev_files), 3)
        for fn in ev_files:
            self.assertRegex(fn, r"^[A-Za-z0-9._-]+\.png$")
            self.assertTrue((vis_dir / fn).is_file())
        self.assertEqual(
            persisted["frames"][1]["evidence_filename"],
            persisted["before_after_frames"]["after"][0]["evidence_filename"],
            "Identical source image should be deduplicated to the same evidence_filename",
        )
        self.assertNotIn("evidence_filename", persisted["frames"][2])

        # QaFinalReport.summary() projection must contain evidence_filename and zero absolute disk paths
        qa_rep = QaFinalReport(
            project_id=pid,
            spec_version="v1.0.0",
            passed=False,
            verification_mode="real",
            visual_report=persisted,
        )
        summary = qa_rep.summary()
        vproj = summary.get("visual_report")
        self.assertIsInstance(vproj, dict)
        serialized = json.dumps(vproj, ensure_ascii=False)
        self.assertNotIn(str(self.root), serialized)
        self.assertNotIn("temp_capture", serialized)
        self.assertNotIn("capture_bundle_path", serialized)
        self.assertEqual(vproj["checks_summary"]["passed_count"], 2)
        self.assertEqual(vproj["frames"][0]["evidence_filename"], persisted["frames"][0]["evidence_filename"])
        self.assertNotIn("path", vproj["frames"][0])
        self.assertEqual(vproj["visual_vlm_review"]["defects"][0]["region_bbox_norm"], [0.24, 0.2, 0.75, 0.78])
        self.assertEqual(vproj["before_after_frames"]["selected_after"], "accepted")
        self.assertEqual(
            vproj["before_after_frames"]["before"][0]["evidence_filename"],
            persisted["before_after_frames"]["before"][0]["evidence_filename"],
        )


class VisualEvidenceAndStudioVisualCraftHttpTests(unittest.TestCase):
    """End-to-end local HTTP tests for read-only visual evidence & Studio visual_craft APIs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._prev_pool_env = os.environ.get("SE_MODEL_POOL_PATH")
        self.pool_path = self.tmp / "isolated_model_pool.json"
        os.environ["SE_MODEL_POOL_PATH"] = str(self.pool_path)

        # Boot isolated standalone L3 server (port 0)
        l3_cfg = {
            "state_root": str(self.tmp / "l3_state"),
            "workspace_root": str(self.tmp / "l3_ws"),
            "handoff_root": str(self.tmp / "handoff"),
        }
        self.l3_rt = StandaloneExecutionRuntime(l3_cfg, base_dir=REPO_ROOT, force_mock=True)
        self.l3_srv = ExecutionHTTPServer(("127.0.0.1", 0), self.l3_rt, REPO_ROOT / "frontend")
        self.l3_port = self.l3_srv.server_address[1]
        self.l3_thread = threading.Thread(target=self.l3_srv.serve_forever, daemon=True)
        self.l3_thread.start()

        # Boot isolated Studio server proxying to L3 (port 0)
        d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
        d_cfg["state_root"] = str(self.tmp / "d_state")
        d_cfg["memory_root"] = str(self.tmp / "d_state" / "memory")
        d_cfg["handoff_root"] = str(self.tmp / "handoff")
        self.d_eng = DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)

        o_cfg = load_runtime_config(Path("orchestrator_runtime.yaml"), REPO_ROOT)
        o_cfg["state_root"] = str(self.tmp / "o_state")
        o_cfg["workspace_root"] = str(self.tmp / "o_ws")
        o_cfg["handoff_root"] = str(self.tmp / "handoff")
        self.o_eng = OrchestratorEngine(o_cfg, base_dir=REPO_ROOT, force_mock=True)

        self.studio_srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            self.d_eng,
            self.o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_url=f"http://127.0.0.1:{self.l3_port}",
        )
        self.studio_port = self.studio_srv.server_address[1]
        self.studio_thread = threading.Thread(target=self.studio_srv.serve_forever, daemon=True)
        self.studio_thread.start()

    def tearDown(self) -> None:
        self.studio_srv.shutdown()
        self.studio_srv.server_close()
        self.l3_srv.shutdown()
        self.l3_srv.server_close()
        if self._prev_pool_env is None:
            os.environ.pop("SE_MODEL_POOL_PATH", None)
        else:
            os.environ["SE_MODEL_POOL_PATH"] = self._prev_pool_env
        self._tmp.cleanup()

    def test_visual_evidence_http_serving_and_security_guards(self) -> None:
        pid = "proj-vis-http"
        vis_dir = Path(self.l3_rt.state_root) / pid / "evidence" / "visual"
        vis_dir.mkdir(parents=True, exist_ok=True)
        png_bytes = _make_png_bytes(16, 16, (10, 140, 220))
        (vis_dir / "qa_final_01_ready.png").write_bytes(png_bytes)

        # Outside secret file to prove traversal never leaks it
        secret_file = Path(self.l3_rt.state_root) / pid / "evidence" / "secret.txt"
        secret_file.write_text("TOP_SECRET_DO_NOT_LEAK", encoding="utf-8")
        outside_png = Path(self.l3_rt.state_root) / pid / "evidence" / "outside.png"
        outside_png.write_bytes(png_bytes)

        # 1. Direct L3 GET valid PNG
        code, hdrs, data = _http_request(
            self.l3_port, "GET", f"/api/projects/{pid}/visual-evidence/qa_final_01_ready.png"
        )
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn("private", hdrs.get("cache-control", ""))
        self.assertEqual(data, png_bytes)

        # 2. Studio proxy GET /execution/api/projects/<pid>/visual-evidence/<filename>
        code_p, hdrs_p, data_p = _http_request(
            self.studio_port,
            "GET",
            f"/execution/api/projects/{pid}/visual-evidence/qa_final_01_ready.png",
        )
        self.assertEqual(code_p, 200)
        self.assertEqual(hdrs_p.get("content-type"), "image/png")
        self.assertEqual(hdrs_p.get("x-content-type-options"), "nosniff")
        self.assertEqual(data_p, png_bytes)

        # 3. Missing image -> 404 JSON
        code_404, _, data_404 = _http_request(
            self.l3_port, "GET", f"/api/projects/{pid}/visual-evidence/missing_frame.png"
        )
        self.assertEqual(code_404, 404)
        self.assertEqual(json.loads(data_404)["error_code"], "ERR_VISUAL_EVIDENCE_NOT_FOUND")

        # 4. Path traversal & non-image extensions -> strictly rejected (never 200, never leaks secret)
        bad_paths = [
            f"/api/projects/{pid}/visual-evidence/..%2Fsecret.txt",
            f"/api/projects/{pid}/visual-evidence/..%2Foutside.png",
            f"/api/projects/{pid}/visual-evidence/..%5Coutside.png",
            f"/api/projects/{pid}/visual-evidence/sub/qa_final_01_ready.png",
            f"/api/projects/{pid}/visual-evidence/evil.py",
            f"/api/projects/{pid}/visual-evidence/report.json",
            f"/api/projects/..%2Fbad/visual-evidence/qa_final_01_ready.png",
        ]
        for bad in bad_paths:
            st, _, payload = _http_request(self.l3_port, "GET", bad)
            self.assertIn(st, (400, 403, 404), f"Expected rejection for {bad}, got {st}")
            self.assertNotIn(b"TOP_SECRET_DO_NOT_LEAK", payload)

        # 5. Oversize file -> 413 ERR_VISUAL_EVIDENCE_TOO_LARGE
        big_png = vis_dir / "oversized.png"
        big_png.write_bytes(b"\x89PNG" + b"0" * 1024)
        with patch.object(_limits, "VISUAL_EVIDENCE_MAX_BYTES", 512):
            code_413, _, data_413 = _http_request(
                self.l3_port, "GET", f"/api/projects/{pid}/visual-evidence/oversized.png"
            )
            self.assertEqual(code_413, 413)
            self.assertEqual(json.loads(data_413)["error_code"], "ERR_VISUAL_EVIDENCE_TOO_LARGE")

    def test_studio_visual_craft_read_write_clear_and_secret_redaction(self) -> None:
        # 1. GET /api/studio/model-library keeps 5 slots unchanged & returns visual_craft_resolved
        code, _, raw = _http_request(self.studio_port, "GET", "/api/studio/model-library")
        self.assertEqual(code, 200)
        lib = json.loads(raw)
        self.assertEqual(len(lib["slots"]), 5)
        self.assertIsNone(lib["visual_craft"])
        self.assertIsInstance(lib.get("visual_craft_resolved"), dict)
        self.assertNotIn('"api_key":', json.dumps(lib))

        # 2. GET /api/studio/model-pool attaches model_library snapshot
        code_mp, _, raw_mp = _http_request(self.studio_port, "GET", "/api/studio/model-pool")
        self.assertEqual(code_mp, 200)
        mp_data = json.loads(raw_mp)
        self.assertIsInstance(mp_data.get("model_library"), dict)
        self.assertEqual(len(mp_data["model_library"]["slots"]), 5)

        # 3. POST /api/studio/model-library/visual-craft saves valid override and redacts api_key
        secret_key = "sk-visual-craft-ultra-secret-999"
        code_set, _, raw_set = _http_request(
            self.studio_port,
            "POST",
            "/api/studio/model-library/visual-craft",
            body={
                "visual_craft": {
                    "adapter": "api",
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_base": "https://api.openai.com/v1",
                    "api_key_env": "OPENAI_API_KEY",
                    "api_key": secret_key,
                }
            },
        )
        self.assertEqual(code_set, 200, raw_set.decode("utf-8", errors="replace"))
        set_data = json.loads(raw_set)
        self.assertTrue(set_data["ok"])
        self.assertEqual(set_data["visual_craft"]["model"], "gpt-4o")
        self.assertTrue(set_data["visual_craft"]["has_api_key"])
        self.assertNotIn("api_key", set_data["visual_craft"])
        self.assertNotIn(secret_key, raw_set.decode("utf-8", errors="replace"))
        self.assertEqual(set_data["visual_craft_resolved"]["resolved_from_slot"], "visual_craft")

        # 4. Invalid override fails closed with HTTP 400 and clear Chinese message
        for bad_spec in (
            {"adapter": "mock", "provider": "mock", "model": "mock"},
            {"adapter": "api", "provider": "openai", "model": ""},
            {"adapter": "api", "provider": "unknown_provider", "model": "foo"},
            {"adapter": "api", "provider": "openai", "model": "gpt-4o", "api_base": "ftp://evil.local"},
        ):
            code_bad, _, raw_bad = _http_request(
                self.studio_port,
                "POST",
                "/api/studio/model-library/visual-craft",
                body={"visual_craft": bad_spec},
            )
            self.assertEqual(code_bad, 400, f"Expected 400 for {bad_spec}, got {code_bad}: {raw_bad}")
            err_obj = json.loads(raw_bad)
            self.assertEqual(err_obj["error_code"], "ERR_VISUAL_CRAFT_INVALID")
            self.assertTrue(bool(err_obj.get("message")))

        # 5. Clear override restores auto-routing
        code_clr, _, raw_clr = _http_request(
            self.studio_port,
            "POST",
            "/api/studio/model-library/visual-craft",
            body={"clear_visual_craft": True},
        )
        self.assertEqual(code_clr, 200)
        clr_data = json.loads(raw_clr)
        self.assertIsNone(clr_data["visual_craft"])
        self.assertEqual(len(clr_data["library"]["slots"]), 5)
        self.assertNotEqual(
            (clr_data.get("visual_craft_resolved") or {}).get("resolved_from_slot"),
            "visual_craft",
        )


if __name__ == "__main__":
    unittest.main()

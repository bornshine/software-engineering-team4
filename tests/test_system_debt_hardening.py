from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from deliberation.engine import _default_canon_for_project
from deliberation.server import DeliberationRequestHandler, _MAX_REQUEST_BODY_BYTES as L1_MAX_BODY
from deliberation.state_store import (
    DeliberationStateStore,
    _MAX_LIVE_BUFFER_CHANNELS,
    atomic_write_text as l1_atomic_write_text,
)
from deliberation.step2_skeleton import _sanitize_skeleton_dict
from execution_plane.total_adapter import resolve_delegated_target_branches, resolve_delegation
from orchestrator.state_store import atomic_write_text as l2_atomic_write_text
from se_contracts.state_owner import atomic_write_text as shared_atomic_write_text
from studio.server import (
    StudioRequestHandler,
    _MAX_REQUEST_BODY_BYTES as STUDIO_MAX_BODY,
    _RequestBodyError,
    _parse_content_length,
    _parse_exec_endpoint,
)
from tools.export_godot_web import resolve_godot_templates_dir, safe_extract_zip


class TestSystemDebtHardening(unittest.TestCase):
    def test_parse_exec_endpoint_http_https_and_ports(self) -> None:
        self.assertEqual(
            _parse_exec_endpoint("http://127.0.0.1"),
            ("http", "127.0.0.1", 80, "http://127.0.0.1"),
        )
        self.assertEqual(
            _parse_exec_endpoint("https://exec.example.com"),
            ("https", "exec.example.com", 443, "https://exec.example.com"),
        )
        self.assertEqual(
            _parse_exec_endpoint("https://exec.example.com:9443/prefix"),
            ("https", "exec.example.com", 9443, "https://exec.example.com:9443"),
        )
        self.assertEqual(
            _parse_exec_endpoint("http://127.0.0.1:18081"),
            ("http", "127.0.0.1", 18081, "http://127.0.0.1:18081"),
        )
        self.assertEqual(
            _parse_exec_endpoint("http://[::1]:8089"),
            ("http", "::1", 8089, "http://[::1]:8089"),
        )
        with self.assertRaises(ValueError):
            _parse_exec_endpoint("ftp://127.0.0.1:21")

    def test_studio_and_deliberation_content_length_validation(self) -> None:
        self.assertEqual(_parse_content_length({}), 0)
        self.assertEqual(_parse_content_length({"Content-Length": "42"}), 42)
        with self.assertRaises(_RequestBodyError) as bad:
            _parse_content_length({"Content-Length": "not-a-number"})
        self.assertEqual(bad.exception.status, 400)
        with self.assertRaises(_RequestBodyError) as neg:
            _parse_content_length({"Content-Length": "-5"})
        self.assertEqual(neg.exception.status, 400)
        with self.assertRaises(_RequestBodyError) as huge:
            _parse_content_length({"Content-Length": str(STUDIO_MAX_BODY + 1)})
        self.assertEqual(huge.exception.status, 413)

        # StudioRequestHandler._read_json
        sh = StudioRequestHandler.__new__(StudioRequestHandler)
        sh.headers = {"Content-Length": "abc"}
        sh.rfile = io.BytesIO(b"")
        with self.assertRaises(_RequestBodyError) as sh_bad:
            sh._read_json()
        self.assertEqual(sh_bad.exception.status, 400)
        sh.headers = {"Content-Length": str(STUDIO_MAX_BODY + 10)}
        with self.assertRaises(_RequestBodyError) as sh_huge:
            sh._read_json()
        self.assertEqual(sh_huge.exception.status, 413)

        # DeliberationRequestHandler._read_json
        dh = DeliberationRequestHandler.__new__(DeliberationRequestHandler)
        dh.headers = {"Content-Length": "abc"}
        dh.rfile = io.BytesIO(b"")
        with self.assertRaises(Exception) as dh_bad:
            dh._read_json()
        self.assertEqual(dh_bad.exception.code, "ERR_BAD_CONTENT_LENGTH")
        self.assertEqual(dh_bad.exception.details.get("http_status"), 400)

        dh.headers = {"Content-Length": "-1"}
        with self.assertRaises(Exception) as dh_neg:
            dh._read_json()
        self.assertEqual(dh_neg.exception.code, "ERR_BAD_CONTENT_LENGTH")

        dh.headers = {"Content-Length": str(L1_MAX_BODY + 1)}
        with self.assertRaises(Exception) as dh_huge:
            dh._read_json()
        self.assertEqual(dh_huge.exception.code, "ERR_PAYLOAD_TOO_LARGE")
        self.assertEqual(dh_huge.exception.details.get("http_status"), 413)

        dh.headers = {"Content-Length": "11"}
        dh.rfile = io.BytesIO(json.dumps({"a": 1}).encode("utf-8"))
        self.assertEqual(dh._read_json(), {"a": 1})

    def test_atomic_write_retries_permission_error_and_live_buffer_cap(self) -> None:
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for label, fn in (
                ("l1", l1_atomic_write_text),
                ("l2", l2_atomic_write_text),
                ("shared", shared_atomic_write_text),
            ):
                calls = {"n": 0}

                def flaky_replace(src, dst, _calls=calls):
                    _calls["n"] += 1
                    if _calls["n"] < 3:
                        raise PermissionError(5, "Access is denied")
                    return real_replace(src, dst)

                target = root / f"{label}.txt"
                with patch("os.replace", side_effect=flaky_replace), patch("time.sleep"):
                    fn(target, f"hello-{label}")
                self.assertEqual(calls["n"], 3)
                self.assertEqual(target.read_text(encoding="utf-8"), f"hello-{label}")

            store = DeliberationStateStore(root / "state", root / "mem")
            for idx in range(_MAX_LIVE_BUFFER_CHANNELS + 20):
                store.broadcast_live([f"ch-{idx}"], {"kind": "message", "text": f"msg-{idx}"})
            self.assertLessEqual(len(store._live_buffers), _MAX_LIVE_BUFFER_CHANNELS)
            self.assertIn(f"ch-{_MAX_LIVE_BUFFER_CHANNELS + 19}", store._live_buffers)

            q = store.subscribe("proj-a")
            store.unsubscribe("proj-a", q)
            self.assertNotIn("proj-a", store._subscribers)
            lq = store.subscribe_live("live-a")
            store.unsubscribe_live("live-a", lq)
            self.assertNotIn("live-a", store._live_subscribers)

    def test_step2_skeleton_symbol_owner_defaults_to_real_first_sys(self) -> None:
        raw = {
            "root": {"core_experience_promise": "test"},
            "systems": [
                {"sys_id": "SYS-CORE-09", "gdd_id": "GDD-CORE", "title": "核心系统"},
            ],
            "symbol_registry": {
                "states": [{"id": "ST_HP"}],
                "events": [{"id": "EVT_HIT"}],
                "inputs": [{"id": "IN_FIRE"}],
            },
            "world_regions": [],
        }
        norm = _sanitize_skeleton_dict(raw, None)
        self.assertEqual(norm["symbol_registry"]["states"][0]["owner_sys"], "SYS-CORE-09")
        self.assertEqual(norm["symbol_registry"]["events"][0]["owner_sys"], "SYS-CORE-09")
        self.assertEqual(norm["symbol_registry"]["inputs"][0]["owner_sys"], "SYS-CORE-09")

    def test_default_canon_scoped_to_xiyou_fixture(self) -> None:
        user_canon = _default_canon_for_project("my-custom-xiyou-game", "西游题材 Daughter 国新冒险")
        self.assertEqual(len(user_canon), 1)
        self.assertEqual(user_canon[0].canon_id, "CANON-CORE-01")
        fixture_canon = _default_canon_for_project("xiyou-nverguo", "任意种子")
        self.assertGreaterEqual(len(fixture_canon), 4)
        self.assertEqual(fixture_canon[0].canon_id, "CANON-CHAR-01")

    def test_delegated_target_branches_env_extension(self) -> None:
        with patch.dict(os.environ, {"SE_DELEGATED_TARGET_BRANCHES": "team-dev, main, release-2"}, clear=False):
            branches = resolve_delegated_target_branches()
            self.assertIn("team-dev", branches)
            self.assertIn("release-2", branches)
            self.assertIn("bornshinenew", branches)
            self.assertNotIn("main", branches)
            v6 = {
                "delivery_directive": {
                    "mode": "delegated",
                    "responsibilities": {"merge": {"target_branch": "team-dev"}},
                }
            }
            policy = resolve_delegation(v6, "team-dev")
            self.assertEqual(policy["effective_mode"], "delegated")
            self.assertEqual(policy["target_branch"], "team-dev")

    def test_export_godot_web_templates_and_zip_slip_guard(self) -> None:
        win_dir = resolve_godot_templates_dir(
            "4.7.2.stable", platform_name="win32", env={"APPDATA": r"C:\Users\Dev\AppData\Roaming"}
        )
        self.assertEqual(win_dir.parts[-3:], ("Godot", "export_templates", "4.7.2.stable"))
        mac_dir = resolve_godot_templates_dir("4.7.2.stable", platform_name="darwin", env={})
        self.assertEqual(mac_dir.parts[-4:], ("Application Support", "Godot", "export_templates", "4.7.2.stable"))
        linux_dir = resolve_godot_templates_dir(
            "4.7.2.stable", platform_name="linux", env={"XDG_DATA_HOME": "/tmp/xdg"}
        )
        self.assertEqual(linux_dir, Path("/tmp/xdg/godot/export_templates/4.7.2.stable"))
        override_dir = resolve_godot_templates_dir(
            "4.7.2.stable", platform_name="linux", env={"SE_GODOT_TEMPLATES_DIR": "/custom/tpl"}
        )
        self.assertEqual(override_dir, Path("/custom/tpl"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            evil_zip = root / "evil.zip"
            with ZipFile(evil_zip, "w") as zf:
                zf.writestr("../escape.txt", "boom")
            with self.assertRaises(ValueError):
                safe_extract_zip(evil_zip, root / "out")

            abs_zip = root / "abs.zip"
            with ZipFile(abs_zip, "w") as zf:
                zf.writestr("C:/windows/evil.txt", "boom")
            with self.assertRaises(ValueError):
                safe_extract_zip(abs_zip, root / "out2")

            ok_zip = root / "ok.zip"
            with ZipFile(ok_zip, "w") as zf:
                zf.writestr("game/project.godot", "[application]\n")
            safe_extract_zip(ok_zip, root / "out3")
            self.assertTrue((root / "out3/game/project.godot").is_file())


if __name__ == "__main__":
    unittest.main()

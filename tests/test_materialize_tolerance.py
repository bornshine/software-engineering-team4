from __future__ import annotations

import json
import tempfile
import unittest
from base64 import b64encode
from pathlib import Path

import yaml

from execution_plane import materialize
from se_contracts.schemas import OrchestratorError


class MaterializeToleranceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.context = {
            "writable_paths": ["game/"],
            "task_id": "AUD-SCN-001-001",
            "attempt": 1,
        }

    def tearDown(self):
        self._tmp.cleanup()

    def materialize_one(self, entry: dict, *, path: str | None = None):
        if path is not None:
            entry = {**entry, "path": path}
        return materialize({"files": [entry]}, self.context, self.root)

    def test_dict_content_on_index_yaml_writes_json_text(self):
        payload = {
            "items": [
                {
                    "asset_id": "AUD-SCN-001-S01",
                    "file": "game/assets/audio/aud-scn-001-001/scene_01.wav",
                    "duration_sec": 1.2,
                }
            ]
        }
        path = "game/assets/audio/aud-scn-001-001/index.yaml"
        manifest = self.materialize_one({"path": path, "content": payload})
        self.assertEqual([entry.path for entry in manifest.files], [path])
        raw = (self.root / path).read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), payload)
        self.assertEqual(yaml.safe_load(raw), payload)

    def test_list_content_on_text_path_serializes_as_json(self):
        payload = [{"id": 1}, {"id": 2}]
        path = "game/data/list.json"
        self.materialize_one({"path": path, "content": payload})
        self.assertEqual(json.loads((self.root / path).read_text(encoding="utf-8")), payload)

    def test_dict_content_on_binary_path_is_rejected(self):
        with self.assertRaises(OrchestratorError) as raised:
            self.materialize_one({"path": "game/data/sprite.png", "content": {"a": 1}})
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(raised.exception.details["reason"], "unsupported_content_type")
        self.assertEqual(raised.exception.details["path"], "game/data/sprite.png")
        self.assertEqual(raised.exception.details["content_type"], "dict")
        self.assertFalse(raised.exception.details["has_base64"])

    def test_text_path_prefers_content_when_both_given(self):
        path = "game/data/note.yaml"
        with self.assertLogs("execution_plane.ai", level="WARNING") as logs:
            self.materialize_one(
                {
                    "path": path,
                    "content": "a: 1\n",
                    "base64": b64encode(b"b: 2\n").decode("ascii"),
                }
            )
        self.assertEqual((self.root / path).read_text(encoding="utf-8"), "a: 1\n")
        self.assertTrue(any("selected=content" in line for line in logs.output))

    def test_binary_path_prefers_base64_when_both_given(self):
        path = "game/data/tone.wav"
        raw = b"RIFF\x00\x01\x02data"
        with self.assertLogs("execution_plane.ai", level="WARNING") as logs:
            self.materialize_one(
                {
                    "path": path,
                    "content": "ignored text",
                    "base64": b64encode(raw).decode("ascii"),
                }
            )
        self.assertEqual((self.root / path).read_bytes(), raw)
        self.assertTrue(any("selected=base64" in line for line in logs.output))

    def test_text_path_dict_content_with_base64_prefers_content(self):
        path = "game/assets/audio/aud-scn-001-001/index.yaml"
        payload = {"items": [{"asset_id": "AUD-SCN-001-S01"}]}
        with self.assertLogs("execution_plane.ai", level="WARNING") as logs:
            self.materialize_one(
                {
                    "path": path,
                    "content": payload,
                    "base64": b64encode(b"not: used\n").decode("ascii"),
                }
            )
        self.assertEqual(json.loads((self.root / path).read_text(encoding="utf-8")), payload)
        self.assertTrue(any("selected=content" in line for line in logs.output))

    def test_invalid_base64_reports_reason_and_details(self):
        path = "game/data/blob.bin"
        with self.assertRaises(OrchestratorError) as raised:
            self.materialize_one({"path": path, "base64": "!!!not-base64!!!"})
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_RESPONSE")
        details = raised.exception.details
        self.assertEqual(details["reason"], "invalid_base64")
        self.assertEqual(details["path"], path)
        self.assertEqual(details["content_type"], "missing")
        self.assertTrue(details["has_base64"])
        self.assertEqual(details["base64_type"], "str")
        self.assertIn(path, raised.exception.message)
        self.assertFalse((self.root / path).exists())

    def test_missing_content_and_base64_reports_missing_content(self):
        path = "game/data/empty.txt"
        with self.assertRaises(OrchestratorError) as raised:
            self.materialize_one({"path": path})
        details = raised.exception.details
        self.assertEqual(details["reason"], "missing_content")
        self.assertEqual(details["path"], path)
        self.assertEqual(details["content_type"], "missing")
        self.assertFalse(details["has_base64"])

    def test_unsupported_content_type_reports_details(self):
        path = "game/data/num.txt"
        with self.assertRaises(OrchestratorError) as raised:
            self.materialize_one({"path": path, "content": 123})
        details = raised.exception.details
        self.assertEqual(details["reason"], "unsupported_content_type")
        self.assertEqual(details["content_type"], "int")
        self.assertEqual(details["path"], path)

    def test_os_error_preserves_errno_and_strerror(self):
        path = "game/data/conflict.yaml"
        (self.root / path).mkdir(parents=True)
        with self.assertRaises(OrchestratorError) as raised:
            self.materialize_one({"path": path, "content": "a: 1\n"})
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_RESPONSE")
        details = raised.exception.details
        self.assertEqual(details["reason"], "os_error")
        self.assertEqual(details["path"], path)
        self.assertTrue(details["os_error"])
        self.assertIsInstance(details["errno"], int)
        self.assertTrue(details["strerror"])


    def test_result_list_alias_for_files(self):
        # qwen4-max 真跑格式：{"result": [{"path","content"}]}
        path = "game/assets/art/req-art-001/door.svg"
        manifest = materialize(
            {"result": [{"path": path, "content": "<svg/>"}]},
            self.context, self.root)
        self.assertEqual([entry.path for entry in manifest.files], [path])
        self.assertEqual((self.root / path).read_text(encoding="utf-8"), "<svg/>")

    def test_result_alias_still_enforces_write_scope(self):
        with self.assertRaises(OrchestratorError):
            materialize(
                {"result": [{"path": "outside/evil.txt", "content": "x"}]},
                self.context, self.root)


if __name__ == "__main__":
    unittest.main()

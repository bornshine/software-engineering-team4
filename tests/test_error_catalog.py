from __future__ import annotations

import re
import unittest
from pathlib import Path

from se_contracts.error_catalog import (
    ERROR_CATALOG,
    extract_error_code,
    format_error_text,
    get_error_entry,
    humanize_error,
    list_error_catalog,
)

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = (
    "deliberation",
    "orchestrator",
    "execution_plane",
    "se_contracts",
    "studio",
    "engine_plugins",
    "plugins",
)


class ErrorCatalogTests(unittest.TestCase):
    def test_every_backend_error_code_has_catalog_entry(self):
        codes = set()
        for rel in SCAN_DIRS:
            base = ROOT / rel
            files = [base] if base.is_file() else list(base.rglob("*.py"))
            for path in files:
                if path.name == "error_catalog.py":
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                codes.update(re.findall(r"ERR_[A-Z0-9_]+", text))
        codes.discard("ERR_X")  # 文档/占位符
        missing = sorted(codes - set(ERROR_CATALOG))
        self.assertEqual(missing, [], f"以下错误码缺少人话字典：{missing}")

    def test_catalog_entries_have_human_fields(self):
        self.assertGreaterEqual(len(ERROR_CATALOG), 200)
        for code, entry in ERROR_CATALOG.items():
            self.assertTrue(code.startswith("ERR_"), code)
            for field in ("title", "meaning", "action", "layer", "severity"):
                self.assertTrue(str(entry.get(field) or "").strip(), f"{code} 缺少 {field}")
            self.assertIn(entry["layer"], {"L1", "L2", "L3", "通用"}, code)

    def test_humanize_known_code_and_stored_text(self):
        h = humanize_error(
            code="ERR_STEP2_MERGE_REWRITE_FAILED",
            message="[ERR_STEP2_MERGE_REWRITE_FAILED] 主策划合稿结果无法使用：合稿结果意外增删了核心系统或关键场景节点",
        )
        self.assertTrue(h["known"])
        self.assertEqual(h["code"], "ERR_STEP2_MERGE_REWRITE_FAILED")
        self.assertIn("合稿", h["title"])
        self.assertTrue(h["meaning"])
        self.assertTrue(h["action"])
        self.assertIn("ERR_STEP2_MERGE_REWRITE_FAILED", h["technical_detail"])

        text = format_error_text(message="[ERR_STEP2_PILE_A_PENDING] 还有 2 条修改建议没做决定")
        self.assertNotIn("ERR_", text)
        self.assertIn("修改建议", text)
        self.assertIn("你可以", text)

    def test_unknown_code_gets_friendly_fallback(self):
        h = humanize_error(code="ERR_SOMETHING_NEW_NOT_IN_CATALOG", message="raw detail")
        self.assertFalse(h["known"])
        self.assertTrue(h["title"])
        self.assertTrue(h["meaning"])
        self.assertTrue(h["action"])
        self.assertEqual(h["technical_detail"], "raw detail")
        self.assertEqual(get_error_entry("")["code"], "")

    def test_extract_error_code(self):
        self.assertEqual(extract_error_code("[ERR_STEP2_NO_SKELETON] 尚未起草"), "ERR_STEP2_NO_SKELETON")
        self.assertEqual(extract_error_code("ERR_BAD_JSON: boom"), "ERR_BAD_JSON")
        self.assertEqual(extract_error_code("没有错误码"), "")

    def test_list_error_catalog_payload(self):
        payload = list_error_catalog()
        self.assertEqual(payload["count"], len(ERROR_CATALOG))
        self.assertIn("L1", payload["layers"])
        self.assertIn("L3", payload["layers"])
        self.assertTrue(any(e["code"] == "ERR_STEP2_MERGE_REWRITE_FAILED" for e in payload["entries"]))
        self.assertTrue(payload["fallback"]["title"])


if __name__ == "__main__":
    unittest.main()

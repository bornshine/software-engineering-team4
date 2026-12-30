"""Item 38 batch B regression tests: backend context budget alignment.

Covers:
1. P0-2A: single-group ``AI.REVIEW.v1`` excerpts raise the per-file cap to 64K
   and prioritize common entry scripts so a 45KB ``game/src/main.gd`` stays
   fully visible while auxiliary files share the remaining total budget.
2. P0-2B: ``INTEG-RUNTIME`` rework reference excerpts raise named/main caps to
   64K / total to 88K, keeping 45KB main entries intact, unmentioned auxiliary
   files capped at 3.2K, and read-only JSON summaries non-empty.
3. P0-2C: repair localization keeps all four failure opinions in a ~2.5K
   reason (4000-char model limit; audit view stays 600) and normalizes Godot
   ``res://...::symbol:line`` structured targets into ``game/`` paths.
4. P0-2D / P1-2E: total-rejection feedback cap is 8K, ``_clip_feedback_text``
   keeps both leading location and trailing fix advice, and the QA-FINAL
   rework checklist reason limit is aligned to 2000.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from execution_plane._service_produce import (
    INTEG_REF_AUX_FILE_CHAR_CAP,
    INTEG_REF_NAMED_FILE_CHAR_CAP,
    INTEG_REF_READONLY_JSON_RESERVE_CHARS,
    INTEG_REF_TOTAL_CHAR_BUDGET,
    _TOTAL_REJECTION_FEEDBACK_MAX_CHARS,
    _apply_integ_reference_budget,
    _clip_feedback_text,
    _extract_total_rejection_feedback,
)
from execution_plane._service_total import (
    QA_FINAL_REWORK_CHECKLIST_REASON_LIMIT,
    build_qa_final_rework_checklist,
)
from execution_plane.artifacts import (
    REVIEW_FILE_TEXT_LIMIT,
    REVIEW_PRIORITY_BASENAMES,
    REVIEW_TOTAL_TEXT_BUDGET,
    artifact_file,
    review_text_excerpts,
)
from execution_plane.integ_runtime import (
    _PER_FILE_CAP,
    _TOTAL_CAP,
    _WRITE_DOMAIN_CAP,
    collect_reference,
)
from execution_plane.repair import (
    REPAIR_AUDIT_REASON_LIMIT,
    REPAIR_INPUT_REASON_LIMIT,
    _structured_target_files,
    localize_repair_scope,
    repair_failed_checks_audit_view,
)
from se_contracts.hashing import stable_json_sha256


def _artifact(path: str, text: str) -> dict:
    return artifact_file(
        path,
        stable_json_sha256(text),
        text.encode("utf-8"),
    )


class ReviewExcerptBudgetAlignmentTest(unittest.TestCase):
    def test_constants_align_with_l2_qa_64k_and_160k(self) -> None:
        self.assertEqual(REVIEW_FILE_TEXT_LIMIT, 64000)
        self.assertGreaterEqual(REVIEW_TOTAL_TEXT_BUDGET, 160000)
        for name in ("main.gd", "main.js", "main.ts", "main.tscn", "index.html", "project.godot"):
            self.assertIn(name, REVIEW_PRIORITY_BASENAMES)

    def test_45kb_main_gd_is_fully_visible_while_aux_files_stay_budgeted(self) -> None:
        main_gd = "// HEAD_MAIN_GD\n" + ("# main entry logic line\n" * 1900) + "\n// TAIL_MAIN_GD\n"
        self.assertGreater(len(main_gd), 45000)
        self.assertLess(len(main_gd), REVIEW_FILE_TEXT_LIMIT)
        entries = [_artifact("game/src/main.gd", main_gd)]
        aux_texts = []
        for index in range(3):
            aux = f"# AUX_{index}\n" + ("# auxiliary helper line for budget test\n" * 1100)
            aux_texts.append(aux)
            entries.append(_artifact(f"game/src/modules/aux_{index}.gd", aux))
        self.assertGreater(
            len(main_gd) + sum(len(text) for text in aux_texts),
            REVIEW_TOTAL_TEXT_BUDGET,
        )

        excerpts = review_text_excerpts(entries)
        main_excerpt = excerpts[0]
        self.assertEqual(main_excerpt["text_excerpt"], main_gd)
        self.assertFalse(main_excerpt["text_truncated"])
        self.assertEqual(main_excerpt["excerpt_limit"], len(main_gd))
        self.assertIn("HEAD_MAIN_GD", main_excerpt["text_excerpt"])
        self.assertIn("TAIL_MAIN_GD", main_excerpt["text_excerpt"])

        for aux in excerpts[1:]:
            self.assertTrue(aux["text_truncated"])
            self.assertLess(aux["excerpt_limit"], 40000)
            self.assertIn("truncated at", aux["text_excerpt"])
        self.assertLessEqual(
            sum(item["excerpt_limit"] for item in excerpts),
            REVIEW_TOTAL_TEXT_BUDGET,
        )

    def test_explicit_priority_paths_are_supported(self) -> None:
        primary = "// CUSTOM_ENTRY\n" + ("// primary line\n" * 2000)
        aux = "// aux\n" + ("// aux line\n" * 4000)
        entries = [
            _artifact("game/src/custom_core.gd", primary),
            _artifact("game/src/other_aux.gd", aux),
        ]
        excerpts = review_text_excerpts(
            entries,
            total_budget=50000,
            priority_paths=["game/src/custom_core.gd"],
        )
        self.assertEqual(excerpts[0]["text_excerpt"], primary)
        self.assertFalse(excerpts[0]["text_truncated"])
        self.assertTrue(excerpts[1]["text_truncated"])


class IntegReferenceBudgetAlignmentTest(unittest.TestCase):
    def test_integ_budget_constants(self) -> None:
        self.assertEqual(INTEG_REF_NAMED_FILE_CHAR_CAP, 64000)
        self.assertEqual(INTEG_REF_TOTAL_CHAR_BUDGET, 88000)
        self.assertEqual(INTEG_REF_AUX_FILE_CHAR_CAP, 3200)
        self.assertEqual(_PER_FILE_CAP, 64000)
        self.assertEqual(_TOTAL_CAP, 96000)
        self.assertEqual(_WRITE_DOMAIN_CAP, 76000)

    def test_45kb_main_gd_full_in_integ_rework_budget_aux_capped_json_alive(self) -> None:
        main_gd = "extends Node\n" + ("# main script contract line\n" * 1700)
        self.assertGreater(len(main_gd), 45000)
        aux_gd = "extends Node\n" + ("# unmentioned aux huge file\n" * 2000)
        readonly_summaries = {}
        for index in range(2):
            path = f"game/src/systems/sys-00{index}/sys-00{index}_system.json"
            summary = (
                "[JSON 结构摘要：键/计数/条目形状/样本；全量数据运行时 fetch] "
                + ("{\"states\":[\"ST_A\",\"ST_B\"],\"count\":24,\"sample\":\"x\"} " * 120)
            )
            readonly_summaries[path] = summary

        entries = [
            {
                "path": "game/src/main.gd",
                "write_domain": True,
                "source": "previous_rejected_version",
                "_full_text": main_gd,
            },
            {
                "path": "game/src/modules/aux_huge.gd",
                "write_domain": True,
                "source": "previous_rejected_version",
                "_full_text": aux_gd,
            },
        ]
        for path, summary in readonly_summaries.items():
            entries.append({
                "path": path,
                "write_domain": False,
                "text_excerpt": summary,
                "text_chars": len(summary) + 500,
            })

        budgeted = _apply_integ_reference_budget(entries, prev_fb=["请修复联调逻辑"])
        by_path = {entry["path"]: entry for entry in budgeted}
        total_chars = sum(len(entry.get("text_excerpt") or "") for entry in budgeted)
        self.assertLessEqual(total_chars, INTEG_REF_TOTAL_CHAR_BUDGET)

        main_entry = by_path["game/src/main.gd"]
        self.assertFalse(main_entry.get("truncated"))
        self.assertEqual(main_entry["text_excerpt"], main_gd)

        aux_entry = by_path["game/src/modules/aux_huge.gd"]
        self.assertTrue(aux_entry.get("truncated"))
        self.assertLessEqual(len(aux_entry["text_excerpt"]), INTEG_REF_AUX_FILE_CHAR_CAP)
        self.assertIn("为控制上下文体积已截断", aux_entry["text_excerpt"])

        readonly_total = 0
        for path in readonly_summaries:
            entry = by_path[path]
            self.assertTrue(entry.get("text_excerpt"), path)
            self.assertIn("结构摘要", entry["text_excerpt"])
            readonly_total += len(entry["text_excerpt"])
        self.assertGreaterEqual(
            readonly_total,
            min(INTEG_REF_READONLY_JSON_RESERVE_CHARS, 10000),
        )

    def test_collect_reference_keeps_45kb_godot_main_gd_intact(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item38b-ref-") as tmp:
            root = Path(tmp)
            main_gd = "extends Node\n" + ("# godot main line\n" * 2600)
            self.assertGreater(len(main_gd), 45000)
            (root / "game" / "src").mkdir(parents=True, exist_ok=True)
            (root / "game" / "src" / "main.gd").write_text(main_gd, encoding="utf-8")
            (root / "game" / "project.godot").write_text("config_version=5\n", encoding="utf-8")
            (root / "game" / "scripts").mkdir(parents=True, exist_ok=True)
            (root / "game" / "scripts" / "aux.gd").write_text(
                "extends Node\n" + ("# aux line\n" * 4000), encoding="utf-8"
            )
            sys_dir = root / "game" / "src" / "systems" / "sys-001"
            sys_dir.mkdir(parents=True, exist_ok=True)
            (sys_dir / "sys-001_system.json").write_text(
                json.dumps({"req_id": "SYS-001", "states": ["ST_A"], "transitions": [
                    {"on_input": "IN_A", "set_state": {"ST_A": "+1"}}
                ]}),
                encoding="utf-8",
            )
            ref = collect_reference(root, "head1234", engine="godot4-2d")
            by_path = {entry["path"]: entry for entry in ref["files"]}
            main_entry = by_path["game/src/main.gd"]
            self.assertTrue(main_entry.get("write_domain"))
            self.assertFalse(main_entry.get("truncated"))
            self.assertEqual(main_entry["text_excerpt"], main_gd)
            aux_entry = by_path["game/scripts/aux.gd"]
            self.assertTrue(aux_entry.get("truncated"))
            total = sum(len(entry.get("text_excerpt") or "") for entry in ref["files"])
            self.assertLessEqual(total, _TOTAL_CAP)
            json_entry = by_path["game/src/systems/sys-001/sys-001_system.json"]
            self.assertTrue(json_entry.get("text_excerpt"))
            self.assertIn("结构摘要", json_entry["text_excerpt"])


class RepairLocalizationBudgetAndResPathTest(unittest.TestCase):
    def _files(self):
        return [
            {"path": "game/src/main.gd", "sha256": "a" * 64},
            {"path": "game/scripts/other.gd", "sha256": "b" * 64},
        ]

    def test_2500_char_multi_finding_reason_keeps_all_four_opinions(self) -> None:
        finding_lines = []
        for index in range(1, 5):
            filler = "问题描述与影响范围说明" * 70
            finding_lines.append(
                f"{index}. [OPINION_MARKER_{index}] "
                f"game/src/main.gd::_render_audio:{100 + index} " + filler
            )
        detail = "\n".join(finding_lines)
        self.assertGreater(len(detail), 2400)
        self.assertLess(len(detail), REPAIR_INPUT_REASON_LIMIT)
        checks = [{
            "check_id": "AI.REVIEW.v1",
            "result": "FAIL",
            "detail": detail,
        }]
        out = localize_repair_scope(self._files(), checks, [])
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], ["game/src/main.gd"])
        reason = out["failed_checks"][0]["reason"]
        self.assertEqual(reason, detail.strip())
        self.assertGreater(len(reason), 600)
        for index in range(1, 5):
            self.assertIn(f"OPINION_MARKER_{index}", reason)

        # Persisted audit view stays compact at 600 while the model input keeps 4000.
        audit_view = repair_failed_checks_audit_view(out["failed_checks"])
        self.assertLessEqual(len(audit_view[0]["reason"]), REPAIR_AUDIT_REASON_LIMIT)
        self.assertTrue(audit_view[0]["reason"].endswith("…"))
        self.assertNotIn("OPINION_MARKER_4", audit_view[0]["reason"])

    def test_res_path_structured_target_is_normalized_to_game_path(self) -> None:
        raw = "res://src/main.gd::_render_audio:120"
        check = {
            "check_id": "SYS.L1.v1",
            "result": "FAIL",
            "detail": "res://src/main.gd::_render_audio:120 音频事件未触发",
            "target_files": [raw],
        }
        self.assertEqual(_structured_target_files(check), ["game/src/main.gd"])
        out = localize_repair_scope(self._files(), [check], [], max_files=4)
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], ["game/src/main.gd"])
        self.assertEqual(out["failed_checks"][0]["files"], ["game/src/main.gd"])


class TotalRejectionFeedbackAndClipTest(unittest.TestCase):
    def test_clip_feedback_text_preserves_head_location_and_tail_fix(self) -> None:
        head = "定位：game/src/main.gd::_render_audio:120 未满足 AC-INTEG-2；"
        middle = "中间背景说明与重复上下文" * 200
        tail = "；核心修复建议：在 _render_audio 中按 binds/when 解析并触发音频事件。"
        text = head + middle + tail
        clipped = _clip_feedback_text(text, limit=600, max_lines=8)
        self.assertLessEqual(len(clipped), 600)
        self.assertTrue(clipped.startswith(head[:20]))
        self.assertIn("AC-INTEG-2", clipped)
        self.assertIn("核心修复建议", clipped)
        self.assertIn("_render_audio", clipped)
        self.assertIn("…", clipped)

        lines = [
            f"LINE_{i}: game/src/part{i}.gd " + "detail " * 20
            for i in range(1, 21)
        ]
        clipped_lines = _clip_feedback_text("\n".join(lines), limit=600, max_lines=8)
        self.assertLessEqual(len(clipped_lines), 600)
        self.assertIn("LINE_1:", clipped_lines)
        self.assertIn("LINE_20:", clipped_lines)

    def test_extraction_keeps_location_head_and_fix_tail_with_8k_cap(self) -> None:
        self.assertEqual(_TOTAL_REJECTION_FEEDBACK_MAX_CHARS, 8000)
        finding_detail = (
            "HEAD_LOCATION game/src/main.gd::_render_audio:120 AC-INTEG-2 "
            + ("context filler detail " * 160)
            + "TAIL_DETAIL_FIX"
        )
        fix_hint = (
            "HEAD_FIX_HINT 接通 _render_audio "
            + ("extra suggestion " * 80)
            + "TAIL_FIX_ADVICE 按 binds/when 触发音频"
        )
        rejection = {
            "failure": {
                "code": "E8_L2_QA_FAILED",
                "detail": "QA 判定未通过",
                "evidence": {
                    "l2_reports": {
                        "INTEG-RUNTIME": {
                            "decision": "FAIL",
                            "findings": [{
                                "ac_id": "AC-INTEG-2",
                                "failure_category": "AUDIO",
                                "path": "game/src/main.gd",
                                "detail": finding_detail,
                                "suggested_fix": fix_hint,
                            }],
                        }
                    }
                },
            }
        }
        text = "\n".join(_extract_total_rejection_feedback(rejection, is_integ_runtime=True))
        self.assertLessEqual(len(text), _TOTAL_REJECTION_FEEDBACK_MAX_CHARS)
        self.assertIn("HEAD_LOCATION", text)
        self.assertIn("AC-INTEG-2", text)
        self.assertIn("TAIL_DETAIL_FIX", text)
        self.assertIn("HEAD_FIX_HINT", text)
        self.assertIn("TAIL_FIX_ADVICE", text)

    def test_checklist_reason_limit_aligned_to_2000(self) -> None:
        self.assertEqual(QA_FINAL_REWORK_CHECKLIST_REASON_LIMIT, 2000)
        long_reason = "终检缺陷必须同时整改：" + ("关键缺陷说明；" * 120)
        self.assertGreater(len(long_reason), 600)
        checklist = build_qa_final_rework_checklist(
            "TG-INTEG-RUNTIME", 4, long_reason, []
        )
        self.assertGreater(len(checklist["reason"]), 600)
        self.assertIn(long_reason[:500], checklist["reason"])
        self.assertEqual(checklist["reason"], long_reason)


if __name__ == "__main__":
    unittest.main()

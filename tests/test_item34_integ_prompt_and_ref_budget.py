"""Item 34 track B regression tests.

1. ``produce_rules_for(..., incremental_rework=True)`` removes the
   "整包替换 / 必须完整重交全部必备文件 / 漏交即删除" contradiction for both
   HTML5 and Godot, while ``incremental_rework=False`` keeps first-pass
   delivery requirements.
2. ``enrich_context`` strips SYS declaration-writing rules that conflict with
   INTEG-RUNTIME ``scope_override``.
3. ``collect_reference`` and ``_apply_integ_reference_budget`` never starve
   read-only JSON contract surfaces behind huge write-domain files, and keep
   the total payload strictly under budget.
4. QA-FINAL rework checklist stays complete and deduplicated in
   ``previous_feedback``.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from execution_plane._service_produce import (
    INTEG_REF_AUX_FILE_CHAR_CAP,
    INTEG_REF_READONLY_JSON_RESERVE_CHARS,
    INTEG_REF_TOTAL_CHAR_BUDGET,
    QA_FINAL_REWORK_CHECKLIST_TITLE,
    _apply_integ_reference_budget,
    _compose_previous_feedback,
)
from execution_plane.integ_runtime import (
    _TOTAL_CAP,
    collect_reference,
    enrich_context,
    produce_rules_for,
)

SYS_CONTRACT_RULE_KEYS = (
    "initial_state_rule",
    "transitions_rule",
    "frame_policy_rule",
    "contract_grounding_rule",
    "contract_id_array_rule",
    "scenario_vocabulary",
    "symbol_rule",
)


def _params(engine: str) -> dict:
    if engine == "godot4-2d":
        return {
            "engine": engine,
            "engine_family": "godot",
            "engine_plugin_id": engine,
            "system_req_ids": ["SYS-101"],
            "event_ids": ["EVT_START"],
            "write_scope": [
                "game/project.godot",
                "game/scenes/",
                "game/scripts/",
                "game/src/main.gd",
                "game/tests/integration/",
            ],
            "required_files": [
                "game/project.godot",
                "game/scenes/main.tscn",
                "game/src/main.gd",
                "game/tests/integration/runtime_integration.gd",
            ],
        }
    return {
        "engine": "html5-web",
        "engine_family": "html",
        "engine_plugin_id": "html5-web",
        "system_req_ids": ["SYS-101"],
        "event_ids": ["EVT_START"],
        "write_scope": [
            "game/src/main.js",
            "game/index.html",
            "game/src/modules/",
            "game/tests/integration/",
        ],
        "required_files": [
            "game/src/main.js",
            "game/index.html",
            "game/tests/integration/runtime_integration.test.mjs",
            "game/tests/integration/main_dom_smoke.test.mjs",
        ],
    }


def _minimal_session_bundle(engine: str):
    def table(ids):
        return NS(stage_deliverables=[NS(req_id=item) for item in ids])

    session = NS(
        tech_profile=NS(engine_plugin_id=engine),
        tasks={},
        state_events=NS(states=[], events=[], inputs=[]),
    )
    bundle = NS(
        system_requirements=table(["SYS-101"]),
        narrative_requirements=table([]),
        art_requirements=table([]),
        audio_requirements=table([]),
        gdd_index=NS(modules=[]),
    )
    return session, bundle


class IncrementalReworkPromptTest(unittest.TestCase):
    def test_01_incremental_rework_removes_replacement_conflict_for_both_engines(self) -> None:
        for engine in ("html5-web", "godot4-2d"):
            params = _params(engine)
            incremental = produce_rules_for(params, incremental_rework=True)
            for needle in (
                "返工增量修补模式",
                "严禁整包重抄",
                'source="previous_rejected_version"',
                "delete_paths",
                "平台自动原样保留合并",
            ):
                self.assertIn(needle, incremental, (engine, needle))
            for forbidden in (
                "整包替换",
                "完整重交全部必备文件",
                "漏交即删除",
                "未提及文件逐字保留重交",
                "逐字保留重交",
            ):
                self.assertNotIn(forbidden, incremental, (engine, forbidden))

            first_pass = produce_rules_for(params, incremental_rework=False)
            self.assertIn("必交付文件", first_pass, engine)
            self.assertIn("整包替换", first_pass, engine)
            self.assertIn("漏交即删除", first_pass, engine)
            self.assertNotIn("返工增量修补模式", first_pass, engine)
            for required in params["required_files"]:
                self.assertIn(required, first_pass, (engine, required))
                self.assertIn(required, incremental, (engine, required))


class EnrichContextContractCleanupTest(unittest.TestCase):
    def test_02_enrich_context_strips_sys_declaration_rules_both_engines(self) -> None:
        for engine in ("html5-web", "godot4-2d"):
            session, bundle = _minimal_session_bundle(engine)
            ctx = {
                "output_contract": {
                    "max_files": 4,
                    "engine_plugin_id": engine,
                    "allowed_contract_ids": {"states": [], "events": [], "inputs": []},
                    **{key: f"SYS-ONLY-RULE:{key}" for key in SYS_CONTRACT_RULE_KEYS},
                },
                "guidance_notes": [],
            }
            enriched = enrich_context(ctx, session, bundle)
            out = enriched["output_contract"]
            for key in SYS_CONTRACT_RULE_KEYS:
                self.assertNotIn(key, out, (engine, key))
            self.assertEqual(
                out["required_files"],
                _params(engine)["required_files"],
            )
            self.assertGreaterEqual(out["max_files"], 16)
            self.assertIn("notes", out)
            self.assertNotIn("整包替换", str(out.get("notes") or ""), engine)
            self.assertEqual(out.get("engine_plugin_id"), engine)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _rich_entries(prefix: str, count: int = 24) -> list:
    return [
        {
            "entry_id": f"{prefix}-{index}",
            "line_id": f"{prefix}-LINE-{index}",
            "text": f"{prefix} dialogue sample {index} " * 12,
            "binds": {"state_id": "ST_PHASE", "value": index % 3},
            "when": {"event_trigger": {"event_id": "EVT_START"}},
            "file": f"game/assets/{prefix.lower()}_{index}.png",
            "tags": ["tag-a", "tag-b"],
            "variant": index % 2,
            "weight": index,
            "meta": {"order": index, "group": f"{prefix}-G{index % 4}"},
        }
        for index in range(count)
    ]


class ReferenceBudgetStarvationTest(unittest.TestCase):
    def _build_repo(self, root: Path) -> tuple:
        write_files = {
            "game/src/main.js": "// main\n" + "export const mainValue = 1;\n" * 620,
            "game/index.html": "<!-- index -->\n" + "<div data-slot='x'></div>\n" * 620,
            "game/src/modules/contract_registry.js": "// registry\n" + "export const reg = 1;\n" * 680,
            "game/src/modules/input_handler.js": "// input\n" + "export const inp = 1;\n" * 680,
            "game/src/modules/game_state.js": "// state\n" + "export const st = 1;\n" * 680,
            "game/src/modules/renderer.js": "// render\n" + "export const rd = 1;\n" * 680,
        }
        # Ensure the simulated write domain is genuinely >80KB.
        self.assertGreater(sum(len(text) for text in write_files.values()), 80000)
        for rel, text in write_files.items():
            _write(root / rel, text)
        readonly_json = {}
        for req in ("sys-101", "sys-102"):
            readonly_json[
                f"game/src/systems/{req}/{req}_system.json"
            ] = json.dumps(
                {
                    "req_id": req.upper(),
                    "states": ["ST_PHASE", "ST_SCORE"],
                    "events": ["EVT_START"],
                    "inputs": ["IN_START"],
                    "transitions": [
                        {
                            "on_input": "IN_START",
                            "when_state": {"ST_PHASE": {"lt": 3}},
                            "set_state": {"ST_PHASE": "+1"},
                            "clamp": {"ST_PHASE": [0, 3]},
                            "emit_events": ["EVT_START"],
                        }
                        for _ in range(12)
                    ],
                },
                ensure_ascii=False,
            )
        for name in (
            "narrative_index",
            "art_index",
            "audio_index",
            "module_registry",
            "quest_index",
            "map_index",
            "ui_index",
            "codex_index",
        ):
            readonly_json[f"game/src/generated/{name}.json"] = json.dumps(
                {
                    "index": name,
                    "entries": _rich_entries(name, 24),
                    "bindings": [
                        {
                            "binding_id": f"{name}-B{index}",
                            "binds": {"state_id": "ST_PHASE", "value": index},
                            "when": {"state_condition": {"state_id": "ST_PHASE", "values": [index]}},
                            "target": f"{name}-T{index}",
                            "priority": index,
                        }
                        for index in range(10)
                    ],
                    "channels": [
                        {
                            "channel_id": f"{name}-C{index}",
                            "asset": f"game/assets/audio/{name}_{index}.wav",
                            "loop": bool(index % 2),
                            "volume": 0.4,
                            "category": "sfx",
                        }
                        for index in range(8)
                    ],
                    "count": 24,
                    "version": 1,
                },
                ensure_ascii=False,
            )
        readonly_json[
            "game/src/modules/gdd-m01/module_binding.json"
        ] = json.dumps(
            {
                "module": "gdd-m01",
                "files": ["game/src/modules/gdd-m01/runtime_core.js"],
                "exports": ["createRuntimeCore"],
            },
            ensure_ascii=False,
        )
        self.assertEqual(len(readonly_json), 11)
        for rel, text in readonly_json.items():
            _write(root / rel, text)
        return write_files, readonly_json

    def test_03_collect_reference_and_budget_keep_readonly_json_alive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item34-ref-") as tmp:
            root = Path(tmp)
            write_files, readonly_json = self._build_repo(root)
            ref = collect_reference(root, "head1234", engine="html5-web")
            ref_files = ref["files"]
            by_path = {entry["path"]: entry for entry in ref_files}
            total_collect = sum(
                len(entry.get("text_excerpt") or "") for entry in ref_files
            )
            self.assertLessEqual(total_collect, _TOTAL_CAP)
            self.assertFalse(
                [
                    entry["path"]
                    for entry in ref_files
                    if entry.get("omitted") == "reference_budget_exhausted"
                ]
            )
            for rel in readonly_json:
                entry = by_path.get(rel)
                self.assertIsNotNone(entry, f"readonly JSON missing: {rel}")
                self.assertTrue(entry.get("text_excerpt"), rel)
                self.assertIn("结构摘要", entry["text_excerpt"], rel)
            # The main entry file keeps its full text in collect_reference.
            self.assertTrue(by_path["game/src/main.js"].get("write_domain"))
            self.assertEqual(
                by_path["game/src/main.js"]["text_excerpt"],
                write_files["game/src/main.js"],
            )
            self.assertFalse(by_path["game/src/main.js"].get("truncated"))

            # Simulate service overlay: previous rejected version full text for
            # all write-domain files + kept read-only JSON summaries.
            overlay = [
                {
                    "path": rel,
                    "write_domain": True,
                    "source": "previous_rejected_version",
                    "_full_text": text,
                }
                for rel, text in write_files.items()
            ]
            kept_head = [
                dict(entry)
                for entry in ref_files
                if entry["path"] in readonly_json
            ]
            combined = overlay + kept_head
            prev_fb = ["请修复 game/src/main.js 的联调逻辑"]
            budgeted = _apply_integ_reference_budget(combined, prev_fb=prev_fb)
            budget_by_path = {entry["path"]: entry for entry in budgeted}
            total_budgeted = sum(
                len(entry.get("text_excerpt") or "") for entry in budgeted
            )
            self.assertLessEqual(total_budgeted, INTEG_REF_TOTAL_CHAR_BUDGET)
            self.assertFalse(
                [
                    entry["path"]
                    for entry in budgeted
                    if entry.get("omitted") == "reference_budget_exhausted"
                ]
            )
            for entry in budgeted:
                self.assertTrue(entry.get("text_excerpt"), entry["path"])

            named = budget_by_path["game/src/main.js"]
            self.assertFalse(named.get("truncated"))
            self.assertEqual(
                named["text_excerpt"], write_files["game/src/main.js"]
            )

            readonly_total = 0
            for rel in readonly_json:
                entry = budget_by_path.get(rel)
                self.assertIsNotNone(entry, f"readonly JSON missing after budget: {rel}")
                excerpt = entry.get("text_excerpt") or ""
                self.assertTrue(excerpt, rel)
                readonly_total += len(excerpt)
            self.assertGreaterEqual(
                readonly_total,
                min(INTEG_REF_READONLY_JSON_RESERVE_CHARS, 10000),
            )

            # Unmentioned auxiliary write files are trimmed with an explicit marker.
            aux = budget_by_path["game/src/modules/contract_registry.js"]
            self.assertTrue(aux.get("truncated"))
            self.assertLessEqual(
                len(aux["text_excerpt"]), INTEG_REF_AUX_FILE_CHAR_CAP
            )
            self.assertIn("为控制上下文体积已截断", aux["text_excerpt"])


class QaFinalChecklistCompletenessTest(unittest.TestCase):
    def test_04_checklist_complete_and_not_duplicated_in_previous_feedback(self) -> None:
        checklist = {
            "rework_generation": 3,
            "reason": "终检 2 条缺陷必须一起整改",
            "l2_findings": [
                {
                    "ac_id": "INTEG-RUNTIME-AC2",
                    "category": "ENTRY",
                    "path": "game/src/main.js",
                    "detail": "入口未驱动真实状态变化",
                    "suggested_fix": "接通共享状态推进",
                },
                {
                    "ac_id": "INTEG-RUNTIME-AC5",
                    "category": "INDEX",
                    "path": "game/src/modules/renderer.js",
                    "detail": "未按 binds/when 解析反馈",
                    "suggested_fix": "接入 generated 索引解析",
                },
            ],
        }
        item = {
            "task_id": "INTEG-RUNTIME",
            "feedback": ["单组合流退回：入口抛错"],
            "qa_final_rework_checklist": checklist,
            "versions": [],
        }
        prev_fb, _ = _compose_previous_feedback(item, {})
        joined = "\n".join(str(entry) for entry in prev_fb)
        self.assertTrue(str(prev_fb[0]).startswith(QA_FINAL_REWORK_CHECKLIST_TITLE))
        for needle in (
            "rework_generation=3",
            "终检 2 条缺陷必须一起整改",
            "INTEG-RUNTIME-AC2",
            "入口未驱动真实状态变化",
            "接通共享状态推进",
            "INTEG-RUNTIME-AC5",
            "未按 binds/when 解析反馈",
            "接入 generated 索引解析",
            "单组合流退回：入口抛错",
        ):
            self.assertIn(needle, joined, needle)
        rendered = next(
            str(entry) for entry in prev_fb
            if str(entry).startswith(QA_FINAL_REWORK_CHECKLIST_TITLE)
        )
        self.assertEqual(joined.count(rendered), 1)

        # An echoed checklist in item["feedback"] is not duplicated again.
        echoed = {
            **item,
            "feedback": [rendered, "单组合流退回：入口抛错"],
        }
        prev_fb2, _ = _compose_previous_feedback(echoed, {})
        joined2 = "\n".join(str(entry) for entry in prev_fb2)
        self.assertEqual(joined2.count(rendered), 1)
        self.assertEqual(len(prev_fb2), 2)


if __name__ == "__main__":
    unittest.main()

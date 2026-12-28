"""Regression tests for Track A mine-hunt fixes."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deliberation.adapters.base import AdapterRegistry, AdapterResponse
from deliberation.schemas import (
    CanonFactEntry,
    DeliberationError,
    GameTreeSkeleton,
    RootLocks,
    Step0Boundary,
    Step0FormInput,
    Step3State,
    SymbolRegistry,
    WorldRegionNode,
    WorldSceneLeaf,
)
from deliberation.step0_boundary import run_step0_boundary
from deliberation.step2_skeleton import (
    _append_adr,
    _infer_impacted_refs,
    _sanitize_skeleton_dict,
)
from deliberation.step3_tree_fill import run_step3_tree_fill
from deliberation.step4_auditor import run_step4_audit
from execution_plane.ai import (
    Calls,
    ExecutionAiRunner,
    Model,
    _default_reasoning_effort_for_spec,
)
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError
from se_contracts.level2_qa import evaluate_l2_contract_grounding, run_level2_qa
from se_contracts.schemas import Level1Report, TaskKind, TaskRecord
from se_llm.http_client import resolve_provider_api_key


class _StaticAdapter:
    mode = "mock"
    provider = "mock"
    model = "static"

    def __init__(self, name: str, payload: dict) -> None:
        self.role = name
        self.name = name
        self._payload = payload

    def invoke(self, task_name: str, system_prompt: str, context: dict, **kwargs) -> AdapterResponse:
        return AdapterResponse(
            ok=True,
            payload=dict(self._payload),
            raw_text=json.dumps(self._payload, ensure_ascii=False),
            provider=self.provider,
            model=self.model,
        )


def _make_registry(payload: dict) -> AdapterRegistry:
    reg = AdapterRegistry({}, force_mock=True)
    adp = _StaticAdapter("test-adapter", payload)
    for key in (
        "lead_designer",
        "specialist:system",
        "specialist:narrative",
        "specialist:art",
        "specialist:audio",
        "post_write_auditor",
    ):
        reg._adapters[key] = adp  # type: ignore[assignment]
    return reg


class TestHttpClientProviderKeyIsolation(unittest.TestCase):
    def test_deepseek_and_ollama_do_not_fallback_to_openai_api_key(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-openai-only"}, clear=True):
            self.assertEqual(resolve_provider_api_key("deepseek"), "")
            self.assertEqual(resolve_provider_api_key("ollama", api_base="https://remote-ollama.example/v1"), "")
            self.assertEqual(resolve_provider_api_key("ollama"), "local")
            self.assertEqual(resolve_provider_api_key("openai"), "sk-openai-only")
            self.assertEqual(resolve_provider_api_key("lmstudio"), "sk-openai-only")

        with mock.patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "sk-openai", "DEEPSEEK_API_KEY": "sk-ds", "OLLAMA_API_KEY": "sk-ol"},
            clear=True,
        ):
            self.assertEqual(resolve_provider_api_key("deepseek"), "sk-ds")
            self.assertEqual(resolve_provider_api_key("ollama", api_base="https://remote-ollama.example/v1"), "sk-ol")


class TestExecutionAiTrackA(unittest.TestCase):
    def test_connection_accepts_wrapper_payload_without_mutating_caller(self) -> None:
        runner = ExecutionAiRunner(BudgetGuard({}))
        spec = {"adapter": "mock", "provider": "mock", "model": "mock"}
        wrapped = {"role": "producer:system", "model_spec": dict(spec), **spec}
        snapshot = json.loads(json.dumps(wrapped))

        self.assertTrue(runner.test_connection(dict(spec))["ok"])
        self.assertTrue(runner.test_connection(wrapped)["ok"])
        self.assertTrue(runner.test_connection({"role": "producer:system", "model_spec": dict(spec)})["ok"])
        self.assertEqual(wrapped, snapshot)

        with self.assertRaises(OrchestratorError):
            runner.test_connection({
                "role": "producer:system",
                "model_spec": dict(spec),
                "unexpected_model_field": 123,
            })

    def test_default_reasoning_effort_is_magpie_only(self) -> None:
        self.assertEqual(
            _default_reasoning_effort_for_spec(Model(provider="magpie", model="auto/deepseek-v4.1-flash")),
            "none",
        )
        self.assertEqual(
            _default_reasoning_effort_for_spec(Model(provider="magpie", model="auto/glm-5.4")),
            "low",
        )
        for prov, model_name, extra in (
            ("deepseek", "deepseek-v4.1-flash", {"api_key": "k"}),
            ("deepseek", "deepseek-reasoner", {"api_key": "k"}),
            ("openai", "o3-mini", {"api_key": "k"}),
            ("compatible", "glm-5.4", {"api_base": "https://gw.example/v1", "api_key": "k"}),
            ("ollama", "deepseek-r1:8b", {}),
            ("lmstudio", "qwen3-8b", {}),
        ):
            spec = Model(provider=prov, model=model_name, **extra)
            self.assertEqual(_default_reasoning_effort_for_spec(spec), "", f"{prov}/{model_name}")

    def test_call_api_omits_effort_for_non_magpie_unless_explicit(self) -> None:
        def _ok_resp():
            return io.BytesIO(
                json.dumps({
                    "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 2},
                }).encode("utf-8")
            )

        opener = mock.Mock()
        opener.open.side_effect = lambda req, timeout=None: _ok_resp()
        calls = Calls(BudgetGuard({}), opener=opener)
        ds = Model(provider="deepseek", model="deepseek-v4.1-flash", api_key="k", stream=False)
        self.assertEqual(calls.call(ds, "Return JSON.", {}), {"ok": True})
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertNotIn("reasoning_effort", payload)

        ds_explicit = Model(
            provider="deepseek",
            model="deepseek-v4.1-flash",
            api_key="k",
            stream=False,
            reasoning_effort="low",
        )
        self.assertEqual(calls.call(ds_explicit, "Return JSON.", {}), {"ok": True})
        payload2 = json.loads(opener.open.call_args.args[0].data)
        self.assertEqual(payload2["reasoning_effort"], "low")


class TestDeliberationTrackA(unittest.TestCase):
    def test_step0_handles_string_negatives_bad_anchors_and_punct_normalized_quotes(self) -> None:
        raw_para = "做一款“像素地牢”游戏，单局 60 秒，不要广告、不要联网。"
        reg = _make_registry({
            "seed_idea": "像素地牢短局",
            "suggested_project_name": "pixel-dungeon",
            "negatives": "不要广告，不要联网",
            "explicit_anchors": [
                "bad-string-entry",
                {"key": "主题", "value": "像素地牢", "source_quote": '"像素地牢"'},
                {"key": "单局时长", "value": "60 秒", "source_quote": "单局  60 秒"},
            ],
            "reference_games": "not-a-list",
            "open_slots_for_step1": [],
            "recommended_ideation_mode": "refine",
            "recommended_lead_pillars": ["gameplay"],
        })
        boundary = run_step0_boundary(
            Step0FormInput(input_mode="natural_language", raw_paragraph=raw_para),
            reg,
        )
        self.assertEqual(boundary.negatives, ["不要广告", "不要联网"])
        self.assertTrue(any(a.value == "像素地牢" for a in boundary.explicit_anchors))
        self.assertTrue(any(a.value == "60 秒" for a in boundary.explicit_anchors))

        bad_reg = _make_registry({
            "seed_idea": "像素地牢短局",
            "negatives": [],
            "explicit_anchors": [
                {"key": "幻觉", "value": "不存在", "source_quote": "完全编造的原文引用"},
            ],
            "open_slots_for_step1": [],
        })
        with self.assertRaises(DeliberationError) as ctx:
            run_step0_boundary(
                Step0FormInput(input_mode="natural_language", raw_paragraph=raw_para),
                bad_reg,
            )
        self.assertEqual(ctx.exception.code, "ERR_STEP0_UNGROUNDED_QUOTE")

    def test_step4_cross_table_handles_mixed_symbol_entry_types_and_missing_req_id(self) -> None:
        boundary = Step0Boundary(
            project_id="proj-a",
            input_mode="form",
            seed_idea="测试地牢",
            scope_tier="micro_2d",
            ideation_mode="diverge",
            lead_pillars=["gameplay"],
            derived_pillars=["narrative"],
            narrative_weight_tier="LORE_LIGHT_ATMOSPHERE",
        )
        root_locks = RootLocks(
            commercial_positioning="测试",
            ten_sec_store_pitch="测试",
            core_experience_promise="测试",
        )
        skeleton = GameTreeSkeleton(
            root=root_locks,
            systems=[],
            world_regions=[],
            symbol_registry=SymbolRegistry(),
        )
        step3 = Step3State(
            reduced_gdd_index={"modules": []},
            reduced_requirements={
                "system": {
                    "stage_deliverables": [
                        {
                            "exposed_state_ids": ["ST_HP", {"id": "ST_SCORE"}, None],
                            "emitted_event_ids": ["EVT_HIT", {"id": "EVT_WIN"}, 123],
                        }
                    ]
                },
                "narrative": {
                    "stage_deliverables": [
                        {
                            "tree_path": "WORLD/REG-01/S01",
                            "linked_state_ids": [{"id": "ST_HP"}, {"id": "ST_MISSING"}, ""],
                            "trigger_event_ids": [{"id": "EVT_HIT"}, {"id": "EVT_MISSING"}],
                            "canon_refs": [{"id": "CANON-01"}, {"id": "CANON-MISSING"}],
                        }
                    ]
                },
                "art": {"stage_deliverables": []},
                "audio": {"stage_deliverables": []},
            },
        )
        reg = _make_registry({"issues": []})
        report = run_step4_audit(
            boundary,
            skeleton,
            step3,
            [CanonFactEntry(canon_id="CANON-01", category="world", name="核心规则")],
            [],
            reg,
        )
        codes_and_syms = {(i.code, i.symbol) for i in report.issues}
        self.assertIn(("UNDECLARED_STATE_REF", "ST_MISSING"), codes_and_syms)
        self.assertNotIn(("UNDECLARED_STATE_REF", "ST_HP"), codes_and_syms)
        self.assertIn(("UNDECLARED_EVENT_REF", "EVT_MISSING"), codes_and_syms)
        self.assertNotIn(("UNDECLARED_EVENT_REF", "EVT_HIT"), codes_and_syms)
        self.assertTrue(any(i.code == "UNDECLARED_CANON_REF" for i in report.issues))

    def test_step2_and_step3_do_not_fabricate_sys001_or_gddm01(self) -> None:
        cleaned = _sanitize_skeleton_dict({
            "systems": [],
            "symbol_registry": {
                "states": [{"id": "ST_A", "meaning": "a"}],
                "events": [{"id": "EVT_A", "meaning": "a"}],
                "inputs": [{"id": "IN_A", "meaning": "a"}],
            },
        })
        self.assertEqual(cleaned["symbol_registry"]["states"][0]["owner_sys"], "")
        self.assertEqual(cleaned["symbol_registry"]["events"][0]["owner_sys"], "")
        self.assertEqual(cleaned["symbol_registry"]["inputs"][0]["owner_sys"], "")

        root_locks = RootLocks(
            commercial_positioning="测试",
            ten_sec_store_pitch="测试",
            core_experience_promise="测试",
        )
        empty_skel = GameTreeSkeleton(root=root_locks, systems=[], world_regions=[])
        self.assertEqual(_infer_impacted_refs(None, []), [])
        self.assertEqual(_infer_impacted_refs(empty_skel, ["SYSTEMS/X"]), [])
        adrs = []
        adr = _append_adr(
            adrs,
            trigger="t",
            context="c",
            decision="d",
            rationale="r",
            impacted_refs=[],
            skeleton=empty_skel,
        )
        self.assertEqual(adr.impacted_refs, [])

        boundary = Step0Boundary(
            project_id="p",
            input_mode="form",
            seed_idea="无系统空白测试",
            scope_tier="micro_2d",
            ideation_mode="diverge",
            lead_pillars=["narrative"],
            derived_pillars=["gameplay"],
            narrative_weight_tier="LORE_LIGHT_ATMOSPHERE",
        )
        skel_with_leaf = GameTreeSkeleton(
            root=root_locks,
            systems=[],
            world_regions=[
                WorldRegionNode(
                    region_id="REG-01",
                    tree_path="WORLD/REG-01",
                    title="序章",
                    leaves=[
                        WorldSceneLeaf(
                            scene_id="S01",
                            tree_path="WORLD/REG-01/S01",
                            title="开场",
                            linked_gdd_refs=[],
                            needs={"system": False, "narrative": True, "art": False, "audio": False},
                        )
                    ],
                )
            ],
        )
        reg = _make_registry({
            "emotion_beats": ["起"],
            "deliverable": {
                "title": "开场白",
                "deliverable_spec": "一段简洁开场文字",
                "acceptance_criteria": ["开场清晰"],
            },
        })
        st3 = run_step3_tree_fill(boundary, skel_with_leaf, [], reg)
        deliv = st3.world_fills["S01"].deliverables[0]
        self.assertEqual(deliv.linked_gdd_ref, "")
        self.assertNotEqual(deliv.linked_gdd_ref, "GDD-M01")


class TestLevel2QaTrackA(unittest.TestCase):
    def test_mock_req_defect_does_not_hardcode_nverguo(self) -> None:
        task = TaskRecord(
            task_id="SYS-999",
            kind=TaskKind.SYS,
            title="星际护盾充能",
            dev_stage="DEV_STAGE_3",
            role="ROLE_SYS",
        )
        bundle = SimpleNamespace(
            system_requirements=SimpleNamespace(stage_deliverables=[]),
            narrative_requirements=SimpleNamespace(stage_deliverables=[]),
            art_requirements=SimpleNamespace(stage_deliverables=[]),
            audio_requirements=SimpleNamespace(stage_deliverables=[]),
            raw_searchable_texts=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            report = run_level2_qa(
                task,
                {
                    "acceptance_criteria": [{"ac_id": "AC-1", "text": "验证充能"}],
                    "injected_faults": ["req_defect_valid"],
                    "attempt": 1,
                },
                Level1Report(passed=True, details={"changed_files": []}),
                bundle,
                Path(tmp),
                changed_files=[],
                is_mock_mode=True,
                qa_config={"mode": "mock"},
            )
        self.assertEqual(report.decision, "FAIL")
        self.assertTrue(report.findings)
        quote = report.findings[0].requirement_quote or ""
        self.assertNotIn("女儿国", quote)
        self.assertEqual(quote, "星际护盾充能")

    def test_evaluate_contract_grounding_does_not_fallback_to_xiyou_system_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "game/src/systems/sys-001").mkdir(parents=True)
            (root / "game/src/systems/sys-001/sys-001_system.json").write_text(
                '{"req_id":"SYS-001","transitions":[{"on_input":"IN_GO","set_state":{"ST_GAME_STATE":"won"}}]}',
                encoding="utf-8",
            )
            (root / "game/scripts").mkdir(parents=True)
            (root / "game/scenes").mkdir(parents=True)
            (root / "game/tests/integration").mkdir(parents=True)
            (root / "game/project.godot").write_text(
                '[application]\nrun/main_scene="res://scenes/main.tscn"\n',
                encoding="utf-8",
            )
            (root / "game/scenes/main.tscn").write_text(
                '[gd_scene format=3]\n[ext_resource type="Script" path="res://src/main.gd" id="1"]\n',
                encoding="utf-8",
            )
            (root / "game/scripts/runtime_core.gd").write_text(
                'extends RefCounted\nfunc get_se_state() -> String:\n    return "playing"\n',
                encoding="utf-8",
            )
            (root / "game/src/main.gd").write_text(
                'extends Node2D\nconst RuntimeCore = preload("res://scripts/runtime_core.gd")\nvar se_state := "playing"\nfunc se_drive(_a: String) -> void:\n    pass\n',
                encoding="utf-8",
            )
            (root / "game/tests/integration/runtime_integration.gd").write_text(
                'extends SceneTree\nfunc _init() -> void:\n    quit(0)\n',
                encoding="utf-8",
            )
            task = TaskRecord(
                task_id="INTEG-RUNTIME",
                kind=TaskKind.SYS,
                title="运行时联调",
                dev_stage="DEV_STAGE_3",
                role="ROLE_SYS",
            )
            ctx = {"output_contract": {"engine_plugin_id": "godot4-2d"}}
            candidate_files = [
                "game/project.godot",
                "game/scenes/main.tscn",
                "game/scripts/runtime_core.gd",
                "game/src/main.gd",
                "game/tests/integration/runtime_integration.gd",
            ]
            res = evaluate_l2_contract_grounding(task, ctx, root, candidate_files)
            joined = "\n".join(res["precheck"].get("runtime_static_violations") or [])
            self.assertNotIn("sys-001_system.json", joined)
            self.assertNotIn("sys-002_system.json", joined)


if __name__ == "__main__":
    unittest.main()

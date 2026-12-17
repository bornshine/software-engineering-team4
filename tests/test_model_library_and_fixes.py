from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import Mock

import yaml

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import GameTreeSkeleton, Step0Boundary
from deliberation.step2_skeleton import _sanitize_skeleton_dict, clamp_pacing_budget
from deliberation.step3_tree_fill import _sanitize_deliverable_dict
from execution_plane.ai import Calls, Model
from execution_plane.asset_synth import materialize_assets
from execution_plane.server import StandaloneExecutionRuntime
from model_library import ModelLibraryStore
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.harness_bootstrap import CANONICAL_REPLAY_CMD, inject_authoritative_replay_harness
from se_contracts.budget import BudgetGuard
from se_contracts.level1 import run_level1_checks
from se_contracts.scenario_runner import _sanitize_authored_scenarios, run_scenarios_replay_with_evidence, validate_scenarios
from se_contracts.schemas import ArtifactFile, ArtifactManifest, ScenarioExpect, ScenarioSpec, ScenarioStep
from se_llm import extract_json_object
from studio.server import StudioHTTPServer

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class TestModelLibraryAndFixes(unittest.TestCase):
    def test_model_library_scheme_a_heterogeneity_and_three_layer_expand(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ModelLibraryStore(Path(tmp) / "_model_library.json")
            snap = store.get_snapshot()
            self.assertEqual(snap["active_preset"], "magpie_free_economy")
            self.assertEqual(len(snap["slots"]), 5)
            slot_models = {s["slot"]: s["model"] for s in snap["slots"]}
            # 2026-12-17 用户授权升级：默认预设改用上位替代模型（producer=deepseek-v4-pro，
            # reviewer/QA=qwen3.8-max，架构=glm-5.4，创意=mimo-v2.6-pro，轻量=deepseek-v4.1-flash）。
            self.assertEqual(len(set(slot_models.values())), 5)
            self.assertEqual(
                set(slot_models.values()),
                {
                    "auto/deepseek-v4-pro",
                    "auto/qwen3.8-max",
                    "auto/glm-5.4",
                    "auto/mimo-v2.6-pro",
                    "auto/deepseek-v4.1-flash",
                },
            )
            for m in slot_models.values():
                self.assertTrue(m.startswith("auto/") or m.endswith("-free"), f"Expected free/auto route, got {m}")

            l1 = {a["key"]: a["model"] for a in store.expand_deliberation_agents()}
            self.assertEqual(len(l1), 15)
            # Step1 发牌池 A/B/C 三家异构
            self.assertEqual(len({l1["card_pool:0"], l1["card_pool:1"], l1["card_pool:2"]}), 3)
            # 主策 vs 写后体检员异构
            self.assertNotEqual(l1["lead_designer"], l1["post_write_auditor"])

            l2 = {w["key"]: w["model"] for w in store.expand_orchestrator_workers()}
            # v6.1: ROLE_DAG_ARCHITECT joins the L2 worker roster (6 -> 7).
            self.assertEqual(len(l2), 7)
            self.assertIn("ROLE_DAG_ARCHITECT", l2)
            self.assertNotEqual(l2["ROLE_DAG_ARCHITECT"], l2["ROLE_QA_INTEG"], "DAG architect must be heterogeneous with independent QA")
            # 第二层全部 5 个生产工种均与独立 QA (ROLE_QA_INTEG) 跨厂商异构
            for prod_role in ("ROLE_TECH_LEAD", "ROLE_SYS_DEV", "ROLE_NARRATIVE", "ROLE_ART_2D", "ROLE_AUDIO"):
                self.assertNotEqual(l2[prod_role], l2["ROLE_QA_INTEG"], f"L2 {prod_role} must differ from ROLE_QA_INTEG")

            l3 = store.expand_execution_roster(mode="api")
            prod_by_disc = {p["discipline"]: p["model"] for p in l3["producers"]}
            for disc, prod_model in prod_by_disc.items():
                self.assertNotEqual(
                    prod_model,
                    l3["reviewers"][disc]["model"],
                    f"L3 {disc} producer and reviewer must be heterogeneous",
                )

    def test_l1_contract_guards_pacing_and_deliverable_sanitizer(self):
        boundary = Step0Boundary(
            project_id="demo",
            scope_tier="indie_stylized_2d",
            seed_idea="测试游戏",
            lead_pillars=["gameplay", "narrative"],
            derived_pillars=["art", "audio"],
            narrative_weight_tier="NARRATIVE_HEAVY",
        )
        raw = {
            "milestone_scope": "m1",
            "core_loop_overview": "loop",
            "root": {},
            "symbol_table": {
                "states": [{"state_id": "ST_HP", "owner_sys": "SYS-001", "meaning": "生命"}],
                "events": [{"event_id": "EVT_DIE", "owner_sys": "SYS-001", "meaning": "死亡"}],
                "inputs": [{"input_id": "IN_JUMP", "owner_sys": "SYS-001", "meaning": "跳跃"}],
            },
            "trunks": {
                "systems": [
                    {"sys_id": f"SYS-00{i}", "gdd_id": f"GDD-M0{i}", "title": f"S{i}", "focus_tier": "ANCHOR", "onboarding_phase": "first_5min", "concept_count": 3}
                    for i in range(1, 5)
                ],
                "world_regions": [],
            },
        }
        cleaned = _sanitize_skeleton_dict(raw, boundary)
        skel = GameTreeSkeleton.model_validate(cleaned)
        clamp_pacing_budget(skel, max_first_5min_concepts=3, max_anchor_systems=2)
        self.assertLessEqual(sum(1 for s in skel.systems if s.focus_tier == "ANCHOR"), 2)
        self.assertLessEqual(sum(s.concept_count for s in skel.systems if s.onboarding_phase == "first_5min"), 3)

        # 测试 _sanitize_deliverable_dict（1.4/1.5/1.6/2.1/2.3/2.5）
        sys_clean = _sanitize_deliverable_dict(
            {
                "req_id": "SYS-001",
                "discipline": "narrative",  # 故意错填，应被 force_discipline 纠正
                "linked_gdd_ref": ["GDD-GLOBAL", "GDD-M01"],
                "exposed_state_ids": ["ST_HP"],
                "emitted_event_ids": ["EVT_DIE", "IN_JUMP"],
                "deliverable_spec": "不应出现在系统表",
                "canon_refs": ["CANON-FAKE", "CANON-CORE-01"],
            },
            default_disc="system",
            default_req_id="SYS-001",
            default_tree_path="SYSTEMS/SYS-001",
            default_gdd_ref="GDD-M01",
            valid_gdd_ids={"GDD-M01"},
            valid_canon_ids={"CANON-CORE-01"},
            state_meta={"ST_HP": {"value_type": "int(0..100)", "meaning": "生命"}},
            event_meta={"EVT_DIE": {"meaning": "死亡"}},
            force_discipline="system",
        )
        self.assertEqual(sys_clean["discipline"], "system")
        self.assertEqual(sys_clean["linked_gdd_ref"], "GDD-M01")
        self.assertEqual(sys_clean["exposed_state_ids"], [{"id": "ST_HP", "value_type": "int(0..100)", "meaning": "生命"}])
        self.assertEqual(sys_clean["emitted_event_ids"], [{"id": "EVT_DIE", "meaning": "死亡"}])
        self.assertNotIn("deliverable_spec", sys_clean)
        self.assertEqual(sys_clean["canon_refs"], ["CANON-CORE-01"])

        nar_clean = _sanitize_deliverable_dict(
            {"trigger_event_ids": ["IN_JUMP", "EVT_DIE", "EVT_HALLUCINATED"], "linked_state_ids": ["ST_HP", "ST_FAKE"]},
            default_disc="narrative",
            default_req_id="NAR-001",
            default_tree_path="WORLD/R1/R1_1",
            default_gdd_ref="GDD-M01",
            state_meta={"ST_HP": {"value_type": "int", "meaning": "生命"}},
            event_meta={"EVT_DIE": {"meaning": "死亡"}},
            force_discipline="narrative",
        )
        self.assertEqual(nar_clean["trigger_event_ids"], ["EVT_DIE"])
        self.assertEqual(nar_clean["linked_state_ids"], ["ST_HP"])

        # CANON-CORE-01 不得在 32 字符处截断正常种子创意
        from deliberation.engine import _default_canon_for_project
        long_seed = "暴风雨夜操控旋转灯塔光束驱散海怪并维持煤油燃料，同时与迷雾中漂来的幽灵船打摩斯信号灯对话，抉择是否指引它们靠岸。"
        canons = _default_canon_for_project("lighthouse-test", long_seed)
        self.assertEqual(len(canons), 1)
        self.assertIn("幽灵船打摩斯信号灯对话，抉择是否指引它们靠岸", canons[0].immutable_facts[0])

        # L2 QA _coerce_verify_finding 容错非标准 defect_type（如 ARTIFACT_CORRUPTION）
        from orchestrator.verifier.level2_qa import _coerce_verify_finding
        coerced = _coerce_verify_finding(
            {
                "ac_id": "TECH-001-AC1",
                "result": "FAIL",
                "defect_type": "ARTIFACT_CORRUPTION",
                "evidence": "tsconfig.json has literal \\n",
                "fix_hint": "Fix JSON escaping",
            },
            "TECH-001-AC1",
        )
        self.assertEqual(coerced.result, "FAIL")
        self.assertEqual(coerced.defect_type, "IMPLEMENTATION")
        self.assertIn("[ARTIFACT_CORRUPTION]", coerced.evidence)
        passed_f = _coerce_verify_finding(
            {"ac_id": "TECH-001-AC2", "result": "pass", "defect_type": "NONE", "evidence": "ok"},
            "TECH-001-AC2",
        )
        self.assertEqual(passed_f.result, "PASS")
        self.assertIsNone(passed_f.defect_type)

        # extract_json_object 兼容未转义换行且优先取顶层最大跨度对象（避免误取内部 files[0]）
        raw_with_nl = 'log prefix\n{"files": [{"path": "game/a.txt", "content": "line1\nline2"}], "summary": "ok"}\ntrailer'
        parsed_nl = extract_json_object(raw_with_nl)
        self.assertIn("files", parsed_nl)
        self.assertEqual(parsed_nl["files"][0]["path"], "game/a.txt")

    def test_asset_synth_heals_bad_art_and_aud_and_passes_l1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = OrchestratorEngine({"state_root": str(root / "st"), "workspace_root": str(root / "ws")}, base_dir=ROOT, force_mock=True)
            engine.load_project(FIXTURE)
            session = engine.get_session("xiyou-nverguo")
            bundle = engine._get_bundle(session)

            # ART 坏输入（裸文件名 + 缺 size_px + 缺 base_frame_id）
            art_task = next(t for t in session.tasks.values() if t.kind.value == "ART")
            art_item = next(d for d in bundle.art_requirements.stage_deliverables if d.req_id == art_task.req_id)
            art_dir = root / "art_ws"
            idx_rel = f"game/assets/art/{art_task.req_id.lower()}/index.yaml"
            (art_dir / idx_rel).parent.mkdir(parents=True, exist_ok=True)
            (art_dir / idx_rel).write_text(
                yaml.safe_dump({"items": [{"asset_id": "A1", "file": "bare_icon.png", "kind": "sprite"}]}, allow_unicode=True),
                encoding="utf-8",
            )
            art_ctx = {
                "kind": "ART",
                "task_id": art_task.task_id,
                "writable_paths": list(art_task.writable_paths),
                "requirement": art_item.model_dump(mode="json"),
                "discipline_global_constraints": bundle.art_requirements.global_constraints,
            }
            manifest = materialize_assets(
                kind="ART",
                ctx=art_ctx,
                workdir=art_dir,
                manifest=ArtifactManifest(task_id=art_task.task_id, attempt=1, files=[]),
            )
            rep = run_level1_checks(
                session, bundle, art_task, manifest, art_dir, [f.path for f in manifest.files], is_mock_mode=False
            )
            self.assertTrue(rep.passed, rep.failed_checks)

            # AUD 坏输入（裸文件名 + 非法时长 + 缺 binds）
            aud_task = next(t for t in session.tasks.values() if t.kind.value == "AUD")
            aud_item = next(d for d in bundle.audio_requirements.stage_deliverables if d.req_id == aud_task.req_id)
            aud_dir = root / "aud_ws"
            aud_idx = f"game/assets/audio/{aud_task.req_id.lower()}/index.yaml"
            (aud_dir / aud_idx).parent.mkdir(parents=True, exist_ok=True)
            (aud_dir / aud_idx).write_text(
                yaml.safe_dump({"items": [{"asset_id": "S1", "file": "bad.wav", "duration_sec": "oops"}]}, allow_unicode=True),
                encoding="utf-8",
            )
            aud_ctx = {
                "kind": "AUD",
                "task_id": aud_task.task_id,
                "writable_paths": list(aud_task.writable_paths),
                "requirement": aud_item.model_dump(mode="json"),
                "discipline_global_constraints": bundle.audio_requirements.global_constraints,
            }
            aud_manifest = materialize_assets(
                kind="AUD",
                ctx=aud_ctx,
                workdir=aud_dir,
                manifest=ArtifactManifest(task_id=aud_task.task_id, attempt=1, files=[]),
            )
            aud_rep = run_level1_checks(
                session, bundle, aud_task, aud_manifest, aud_dir, [f.path for f in aud_manifest.files], is_mock_mode=False
            )
            self.assertTrue(aud_rep.passed, aud_rep.failed_checks)

            # 别名键 assets（而非 items）+ 精确大尺寸透明底 SVG + 多条长音频同步 duration_sec
            art_alias_dir = root / "art_alias_ws"
            (art_alias_dir / idx_rel).parent.mkdir(parents=True, exist_ok=True)
            (art_alias_dir / idx_rel).write_text(
                yaml.safe_dump(
                    {
                        "assets": [
                            {"asset_id": "BEAM_01", "file": f"game/assets/art/{art_task.req_id.lower()}/beam_01.svg", "kind": "vfx_beam", "size_px": [1536, 768]},
                            {"asset_id": "BEAM_02", "file": f"game/assets/art/{art_task.req_id.lower()}/beam_02.svg", "kind": "icon", "size_px": "128x128"},
                        ]
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            alias_manifest = materialize_assets(
                kind="ART",
                ctx=art_ctx,
                workdir=art_alias_dir,
                manifest=ArtifactManifest(task_id=art_task.task_id, attempt=1, files=[]),
            )
            self.assertEqual(len(alias_manifest.files), 3)  # index.yaml + 2 svgs
            norm_idx = yaml.safe_load((art_alias_dir / idx_rel).read_text(encoding="utf-8"))
            self.assertNotIn("assets", norm_idx)
            self.assertEqual(len(norm_idx["items"]), 2)
            self.assertEqual(norm_idx["items"][0]["size_px"], [1536, 768])
            beam_svg = (art_alias_dir / norm_idx["items"][0]["file"]).read_text(encoding="utf-8")
            self.assertIn('width="1536" height="768"', beam_svg)
            self.assertNotIn('<rect x="0" y="0" width="1536" height="768"', beam_svg)

            aud_alias_dir = root / "aud_alias_ws"
            (aud_alias_dir / aud_idx).parent.mkdir(parents=True, exist_ok=True)
            (aud_alias_dir / aud_idx).write_text(
                yaml.safe_dump(
                    {
                        "assets": [
                            {"asset_id": "BED_01", "file": "bed_01.wav", "kind": "ambience", "duration_sec": 300},
                            {"asset_id": "SFX_02", "file": "sfx_02.wav", "kind": "sfx", "duration_sec": 1.2},
                        ]
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            aud_alias_manifest = materialize_assets(
                kind="AUD",
                ctx=aud_ctx,
                workdir=aud_alias_dir,
                manifest=ArtifactManifest(task_id=aud_task.task_id, attempt=1, files=[]),
            )
            norm_aud = yaml.safe_load((aud_alias_dir / aud_idx).read_text(encoding="utf-8"))
            self.assertNotIn("assets", norm_aud)
            self.assertGreaterEqual(len(norm_aud["items"]), 2)
            # 2026-12-17 契约统一：AUD 合成器上限从 8.0s 提升至 30.0s（循环/长环境声可到 30s）
            self.assertEqual(norm_aud["items"][0]["duration_sec"], 30.0)
            self.assertEqual(norm_aud["items"][0]["target_loop_sec"], 300.0)
            self.assertGreaterEqual(len(aud_alias_manifest.files), 3)

            # ON / OFF / REWIND 三态几何形态区分与精确 pivot_px
            state_dir = root / "art_states_ws"
            (state_dir / idx_rel).parent.mkdir(parents=True, exist_ok=True)
            (state_dir / idx_rel).write_text(
                yaml.safe_dump(
                    {
                        "items": [
                            {"asset_id": "LIGHTBEAM_ON_VOLUME", "file": "on.svg", "kind": "vfx", "size_px": [512, 256], "pivot_px": [64, 128]},
                            {"asset_id": "LIGHTBEAM_OFF_OUTLINE", "file": "off.svg", "kind": "vfx", "size_px": [512, 256], "pivot_px": [64, 128]},
                            {"asset_id": "LIGHTBEAM_REWIND_PILOT", "file": "rewind.svg", "kind": "vfx", "size_px": [256, 256], "pivot_px": [48, 160]},
                            {"asset_id": "LIGHTBEAM_DISPEL_RESOLVED", "file": "dispel.svg", "kind": "vfx", "size_px": [256, 256]},
                        ]
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            materialize_assets(
                kind="ART",
                ctx=art_ctx,
                workdir=state_dir,
                manifest=ArtifactManifest(task_id=art_task.task_id, attempt=1, files=[]),
            )
            st_idx = yaml.safe_load((state_dir / idx_rel).read_text(encoding="utf-8"))
            svg_on = (state_dir / st_idx["items"][0]["file"]).read_text(encoding="utf-8")
            svg_off = (state_dir / st_idx["items"][1]["file"]).read_text(encoding="utf-8")
            svg_rew = (state_dir / st_idx["items"][2]["file"]).read_text(encoding="utf-8")
            svg_disp = (state_dir / st_idx["items"][3]["file"]).read_text(encoding="utf-8")
            self.assertIn('cx="64" cy="128"', svg_on)
            self.assertIn('stroke-dasharray="14 10"', svg_off)
            self.assertIn('cx="48" cy="160"', svg_rew)
            self.assertIn('stroke-dasharray="16 8"', svg_disp)
            self.assertEqual(len({svg_on, svg_off, svg_rew, svg_disp}), 4)

            # _sanitize_authored_scenarios 兼容 actions 非字符串值并保留合法断言
            sys_item = bundle.system_requirements.stage_deliverables[0]
            first_in = next(i.id for i in session.state_events.inputs if i.req_id == sys_item.req_id)
            first_st = sys_item.exposed_state_ids[0].id
            first_ev = sys_item.emitted_event_ids[0].id
            raw_llm_sc = [
                {
                    "scenario_id": f"{sys_item.req_id}-S01",
                    "req_id": sys_item.req_id,
                    "covers": [f"{sys_item.req_id}-AC1"],
                    "initial_state": {first_st: 0, "ST_HALLUCINATED": 99},
                    "steps": [{"frame": 1, "actions": [{"input": first_in, "delta": 45}]}],
                    "expect": {"final_state": {first_st: 1}, "events_include": [first_ev, "EVT_FAKE"]},
                }
            ]
            sanitized_sc = _sanitize_authored_scenarios(raw_llm_sc, sys_item, session.state_events)
            validate_scenarios(sanitized_sc, sys_item, session.state_events)
            self.assertEqual(sanitized_sc[0].expect.events_include, [first_ev])
            self.assertEqual(sanitized_sc[0].steps[0].actions, [{"input": first_in}])

    def test_authoritative_replay_harness_real_node_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            engine = OrchestratorEngine({"state_root": str(ws / "st"), "workspace_root": str(ws / "ws")}, base_dir=ROOT, force_mock=True)
            engine.load_project(FIXTURE, engine_plugin_id="html5-web")
            session = engine.get_session("xiyou-nverguo")

            main_ws = ws / "proj"
            inject_authoritative_replay_harness(session, main_ws)
            self.assertEqual(session.tech_profile.runtime_harness["scenario_replay"], CANONICAL_REPLAY_CMD)
            self.assertTrue((main_ws / "game" / "tools" / "scenario_replay.mjs").is_file())

            sys_file = main_ws / "game" / "src" / "systems" / "sys-001" / "sys-001_system.json"
            sys_file.parent.mkdir(parents=True, exist_ok=True)
            sys_file.write_text(
                json.dumps(
                    {
                        "req_id": "SYS-001",
                        "inputs": ["IN_CHOOSE_CONCEAL"],
                        "transitions": [
                            {"on_event": "EVT_DRINK_RIVER_WATER", "set_state": {"ST_WATER_CURSE_STAGE": 1}, "emit_events": ["EVT_DRINK_RIVER_WATER"]},
                            {"on_input": "IN_CHOOSE_CONCEAL", "set_state": {"ST_WATER_CURSE_STAGE": "+1"}, "clamp": {"ST_WATER_CURSE_STAGE": [0, 3]}, "emit_events": ["EVT_DRINK_RIVER_WATER"]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            pass_sc = ScenarioSpec(
                scenario_id="SYS-001-S01",
                req_id="SYS-001",
                covers=["SYS-001-AC1"],
                initial_state={"ST_WATER_CURSE_STAGE": 0},
                steps=[
                    ScenarioStep(frame=1, actions=[{"input": "IN_CHOOSE_CONCEAL"}]),
                    ScenarioStep(frame=2, actions=[{"input": "IN_CHOOSE_CONCEAL"}]),
                ],
                expect=ScenarioExpect(final_state={"ST_WATER_CURSE_STAGE": 2}, events_include=["EVT_DRINK_RIVER_WATER"]),
            )
            ok, errs, ev = run_scenarios_replay_with_evidence(
                [pass_sc], main_ws, "SYS-001", replay_cmd=CANONICAL_REPLAY_CMD, is_mock_mode=False
            )
            self.assertTrue(ok, errs)
            self.assertEqual(ev["run_mode"], "REAL")

            fail_sc = pass_sc.model_copy(deep=True)
            fail_sc.expect.final_state["ST_WATER_CURSE_STAGE"] = 9
            ok2, errs2, ev2 = run_scenarios_replay_with_evidence(
                [fail_sc], main_ws, "SYS-001", replay_cmd=CANONICAL_REPLAY_CMD, is_mock_mode=False
            )
            self.assertFalse(ok2)
            self.assertEqual(ev2["per_scenario_results"][0]["exit_code"], 0)
            self.assertEqual(ev2["per_scenario_results"][0]["outcome"], "ASSERTION_FAILED")

    def test_execution_ai_magpie_provider_and_temperature_fallback(self):
        spec = Model(adapter="api", provider="magpie", model="opencode-go/gpt-6-luna")
        spec.check_ready()
        self.assertEqual(spec.access_key(), "magpie")

        err_body = BytesIO(b'{"error":{"code":"unsupported_parameter","message":"Unsupported parameter: temperature"}}')
        err = HTTPError("http://127.0.0.1:3425/v1/chat/completions", 400, "Bad Request", {}, err_body)
        ok_body = BytesIO(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": '{"ping":"ok"}'}}]}).encode())
        opener = Mock()
        opener.open.side_effect = [err, ok_body]
        client = Calls(BudgetGuard({}), opener=opener)
        res = client.call(spec, "Return JSON.", {})
        self.assertEqual(res, {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 2)
        second_payload = json.loads(opener.open.call_args_list[1].args[0].data)
        self.assertNotIn("temperature", second_payload)

    def test_studio_model_library_syncs_all_three_layers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), ROOT)
            d_cfg.update(
                state_root=str(root / "delib"),
                memory_root=str(root / "mem"),
                handoff_root=str(root / "handoff"),
                orchestrator_state_root=str(root / "orch"),
            )
            ch = InMemoryExecutionChannel(blob_root=root / "blobs")
            o_eng = OrchestratorEngine(
                {
                    "state_root": str(root / "orch"),
                    "workspace_root": str(root / "ws"),
                    "execution_templates": [str(ROOT / "examples" / "execution" / "xiyou.yaml")],
                },
                base_dir=ROOT,
                force_mock=True,
                channel=ch,
            )
            o_eng.load_project(FIXTURE)
            exec_rt = StandaloneExecutionRuntime(
                {"state_root": str(root / "exec"), "execution_templates": [str(ROOT / "examples" / "execution" / "xiyou.yaml")]},
                base_dir=ROOT,
                force_mock=True,
            )
            exec_rt.load_handoff(FIXTURE)
            d_eng = DeliberationEngine(d_cfg, base_dir=ROOT, force_mock=True)
            srv = StudioHTTPServer(
                ("127.0.0.1", 0),
                d_eng,
                o_eng,
                studio_frontend_dir=ROOT / "studio_frontend",
                deliberation_frontend_dir=ROOT / "deliberation_frontend",
                orchestrator_frontend_dir=ROOT / "frontend",
                execution_runtime=exec_rt,
            )
            try:
                from threading import Thread
                from urllib.request import Request, urlopen

                th = Thread(target=srv.serve_forever, daemon=True)
                th.start()
                base = f"http://127.0.0.1:{srv.server_port}"
                req = Request(
                    base + "/api/studio/model-library/apply",
                    data=json.dumps({"preset_id": "magpie_free_economy", "force_mock": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=15) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["applied"]["deliberation"], 15)
                # v6.1: 6 + DAG architect (ROLE_DAG_ARCHITECT)
                self.assertEqual(body["applied"]["orchestrator"], 7)
                self.assertEqual(body["applied"]["execution_projects"], ["xiyou-nverguo"])
                # 2026-12-17 用户授权升级：默认预设为上位替代模型（architect=glm-5.4 / vision_qa=qwen3.8-max）
                self.assertEqual(d_eng.registry.get("lead_designer").model, "auto/glm-5.4")
                self.assertEqual(o_eng.qa_registry.get_qa_spec()["model"], "auto/qwen3.8-max")
                # 三个引擎均以显式 --mock(force_mock=True) 启动：模型库接口传 force_mock=false
                # 不得把显式 mock 锁反转成 live；mock 运行必须始终带 mock 标记且不可被误认为真实模式。
                self.assertTrue(d_eng.is_mock_mode(), "显式 --mock 启动的 L1 不得被 API 翻转为 live")
                self.assertEqual(d_eng.get_meta()["mode"], "mock")
                self.assertTrue(o_eng.is_mock_mode(), "显式 --mock 启动的 L2 不得被 API 翻转为 live")
                self.assertTrue(exec_rt.service.force_mock)
                self.assertEqual(body["applied"].get("execution_mode"), "mock", body["applied"])
                l3_ai = exec_rt.ai_settings("xiyou-nverguo")
                self.assertIs(l3_ai.get("force_mock"), True, l3_ai)
                self.assertEqual(l3_ai.get("effective_mode"), "mock", l3_ai)
                self.assertEqual(l3_ai["roster"].get("mode"), "mock", l3_ai)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_step1_four_pillar_decoupled_decks_and_same_pillar_fusion_guard(self):
        from deliberation.runtime_config import load_pillar_angle_decks
        from deliberation.schemas import DeliberationError, Step0FormInput
        from deliberation.step1_ideation import run_step1_tray_fusion_check

        decks = load_pillar_angle_decks(ROOT / "data" / "angle_cards.yaml")
        self.assertEqual(set(decks.keys()), {"gameplay", "narrative", "art", "audio"})
        prefixes = {"gameplay": "GAM-", "narrative": "NAR-", "art": "ART-", "audio": "AUD-"}
        all_ids = set()
        for pillar, (reg, wild) in decks.items():
            self.assertEqual(len(reg), 18)
            self.assertEqual(len(wild), 6)
            for a in [*reg, *wild]:
                self.assertTrue(a.angle_id.startswith(prefixes[pillar]), f"{pillar} got foreign angle {a.angle_id}")
                self.assertNotIn(a.angle_id, all_ids)
                all_ids.add(a.angle_id)
        self.assertEqual(len(all_ids), 96)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), ROOT)
            d_cfg.update(state_root=str(root / "delib"), memory_root=str(root / "mem"), handoff_root=str(root / "handoff"))
            d_eng = DeliberationEngine(d_cfg, base_dir=ROOT, force_mock=True)

            # 分别以 4 个维度开局，确认各自只抽到本维度专属词库视角
            collected_by_pillar = {}
            for p_name in ("gameplay", "narrative", "art", "audio"):
                sess = d_eng.create_project(
                    Step0FormInput(
                        project_id=f"p-{p_name}",
                        project_name=f"测试-{p_name}",
                        input_mode="form",
                        scope_tier="micro_2d",
                        seed_idea="把求职过程中处处碰壁和被白嫖的荒诞经历做成游戏，表达讽刺与愤怒。",
                        lead_pillars=[p_name],
                        ideation_mode="diverge",
                    )
                )
                cards = sess.pillar_states[0].cards
                self.assertEqual(len(cards), 6)
                for c in cards:
                    self.assertEqual(c.pillar, p_name)
                    self.assertTrue(c.angle_id.startswith(prefixes[p_name]), f"{p_name} drew {c.angle_id}")
                collected_by_pillar[p_name] = next(c for c in cards if c.feasibility != "RED")

            # 物理禁止跨维度融合（玩法卡 + 叙事卡强行混融必须报 ERR_STEP1_CROSS_PILLAR_FUSION_FORBIDDEN）
            with self.assertRaises(DeliberationError) as ctx:
                run_step1_tray_fusion_check(
                    [collected_by_pillar["gameplay"], collected_by_pillar["narrative"]],
                    selected_card_ids=[
                        collected_by_pillar["gameplay"].card_id,
                        collected_by_pillar["narrative"].card_id,
                    ],
                    registry=d_eng.registry,
                    pillar_label="gameplay",
                )
            self.assertEqual(ctx.exception.code, "ERR_STEP1_CROSS_PILLAR_FUSION_FORBIDDEN")

    def test_step1_batch_draw_inline_screen_and_zero_wait_prefetch(self):
        from deliberation.adapters.base import AdapterResponse
        from deliberation.runtime_config import load_pillar_angle_decks
        from deliberation.schemas import Step0FormInput
        from deliberation.step1_ideation import draw_and_screen_pillar_cards

        class _FakeBatchApiAdapter:
            mode = "api"

            def __init__(self, role: str, model: str, *, partial_once: bool = False):
                self.role = role
                self.provider = "magpie"
                self.model = model
                self.partial_once = partial_once
                self.calls = []

            def invoke(self, task_kind, system_prompt, user_payload, *, timeout_sec=120):
                self.calls.append(task_kind)
                if task_kind == "step1_draw_cards_batch":
                    angles = user_payload["angles"]
                    emit = angles[:1] if self.partial_once else angles
                    self.partial_once = False
                    return AdapterResponse(
                        ok=True,
                        payload={
                            "cards": [
                                {
                                    "angle_id": a["angle_id"],
                                    "title": f"{a['name']}·叙事",
                                    "pitch": f"围绕{a['name']}展开的荒诞职场叙事切口。",
                                    "card_role_hint": "main",
                                    "core_verb": "多视角回溯面试谎言",
                                    "tension_tradeoff": "揭穿真相会立刻丢掉录用资格",
                                    "angle_hook": "层层反转的职场黑色幽默",
                                    "feasibility": "GREEN",
                                    "screen_note": "体量可控",
                                }
                                for a in emit
                            ]
                        },
                        provider=self.provider,
                        model=self.model,
                    )
                if task_kind == "step1_draw_card":
                    a = user_payload["angle"]
                    return AdapterResponse(
                        ok=True,
                        payload={
                            "title": f"{a['name']}·补抽",
                            "pitch": "单卡兜底补抽的写实3D开放世界巨作。",
                            "card_role_hint": "main",
                            "core_verb": "自由探索超大规模开放世界",
                            "tension_tradeoff": "高昂开发成本导致延期",
                            "angle_hook": "写实3D",
                            "feasibility": "GREEN",
                        },
                        provider=self.provider,
                        model=self.model,
                    )
                raise AssertionError(f"Unexpected task_kind in fast inline mode: {task_kind}")

        class _FakeRegistry:
            def __init__(self, pool):
                self._pool = pool

            def card_pool(self):
                return self._pool

            def get(self, role):
                raise AssertionError(f"Should not invoke external judge in inline mode: {role}")

        reg_ang, wild_ang = load_pillar_angle_decks(ROOT / "data" / "angle_cards.yaml")["narrative"]
        pool = [
            _FakeBatchApiAdapter("card_pool:0", "auto/step-5"),
            _FakeBatchApiAdapter("card_pool:1", "auto/deepseek-v4.1-flash", partial_once=True),
            _FakeBatchApiAdapter("card_pool:2", "auto/glm-5.4"),
        ]
        boundary = Step0Boundary(
            project_id="fast-roll",
            project_name="快速抽卡测试",
            scope_tier="indie_stylized_2d",
            seed_idea="社畜求职讽刺",
            lead_pillars=["narrative"],
            derived_pillars=["gameplay", "art", "audio"],
            narrative_weight_tier="NARRATIVE_HEAVY",
            ideation_mode="diverge",
        )
        p_state = draw_and_screen_pillar_cards(
            boundary,
            "narrative",
            regular_angles=reg_ang,
            wildcard_angles=wild_ang,
            registry=_FakeRegistry(pool),
            reroll_count=0,
        )
        self.assertEqual(len(p_state.cards), 6)
        # 3 家模型各 1 次批量调用；仅故意残缺的 1 家触发 1 次单卡补抽；外部判官调用 0 次
        self.assertEqual(pool[0].calls, ["step1_draw_cards_batch"])
        self.assertEqual(pool[1].calls, ["step1_draw_cards_batch", "step1_draw_card"])
        self.assertEqual(pool[2].calls, ["step1_draw_cards_batch"])
        # 兜底补抽出的「开放世界 / 写实3D」应被 $0 本地护栏自动标 RED 拦截
        self.assertEqual(len(p_state.destroyed_red_ids), 1)

    def test_layer1_model_pool_routing_and_four_pillar_fusion_modes_and_autofix(self):
        from deliberation.schemas import Step0FormInput
        from model_library import ModelPoolStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. 动态模型池多厂商智能路由 + 单模型优雅降级（使用显式模拟本机扫描结果）
            # 该用例验证多厂商路由/异构推荐能力，显式放开 CLI 与贵模型过滤以构造多样化模型池；
            # 默认过滤契约见 test_model_pool_default_filter_blocks_cli_and_expensive。
            pool = ModelPoolStore(
                root / "_model_pool.json",
                auto_discover=False,
                allow_cli=True,
                exclude_expensive=False,
                allow_non_magpie=True,
            )
            mock_discovery = {
                "scanned_at": "2026-12-16T00:00:00Z",
                "sources": [],
                "discovered_models": [
                    {"id": "magpie::auto/step-5", "adapter": "api", "provider": "magpie", "model": "auto/step-5", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/deepseek-v4.1-flash", "adapter": "api", "provider": "magpie", "model": "auto/deepseek-v4.1-flash", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/minimax-m4", "adapter": "api", "provider": "magpie", "model": "auto/minimax-m4", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/glm-5.4", "adapter": "api", "provider": "magpie", "model": "auto/glm-5.4", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/qwen3.8-max", "adapter": "api", "provider": "magpie", "model": "auto/qwen3.8-max", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/mimo-v2.6-pro", "adapter": "api", "provider": "magpie", "model": "auto/mimo-v2.6-pro", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/kimi-k3", "adapter": "api", "provider": "magpie", "model": "auto/kimi-k3", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "cli::codex-cli", "adapter": "cli", "provider": "codex-cli", "runtime": "codex-cli", "model": "", "api_key_env": "OPENAI_API_KEY", "source_id": "cli:codex-cli", "source_name": "Codex CLI (本地)", "source_kind": "cli"},
                ],
                "clis": [],
                "magpie": {"running": True, "models": []},
                "env_keys": {},
            }
            snap = pool.refresh_local_models(discovery_override=mock_discovery, save=True)
            diag = snap["diagnostics"]
            self.assertGreaterEqual(diag["enabled_chat_models"], 8)
            self.assertGreaterEqual(diag["enabled_vendors"], 6)
            self.assertEqual(diag["card_pool_vendors"], 3)
            self.assertGreaterEqual(diag["reviewer_vendors"], 4)
            self.assertTrue(diag["auditor_heterogeneous"])
            self.assertEqual(len(pool.expand_deliberation_agents()), 15)

            # 单模型策略诚实降级并给出透明告警
            single_snap = pool.update({"strategy": "single_model"})
            self.assertEqual(single_snap["diagnostics"]["strategy"], "single_model")
            self.assertTrue(len(single_snap["diagnostics"]["warnings"]) >= 1)

            # 2. Step 0 支持 1~4 维自由排序 + 四维专属融合机制 + 定调预览 + Step 4 一键修复
            d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), ROOT)
            d_cfg.update(state_root=str(root / "delib"), memory_root=str(root / "mem"), handoff_root=str(root / "handoff"))
            d_eng = DeliberationEngine(d_cfg, base_dir=ROOT, force_mock=True)

            sess = d_eng.create_project(
                Step0FormInput(
                    project_id="four-pillar-fusion",
                    project_name="四维融合实测",
                    input_mode="form",
                    scope_tier="indie_stylized_2d",
                    seed_idea="社畜求职讽刺：把求职简历面试变成荒诞的职场通关测试",
                    lead_pillars=["gameplay", "narrative", "art", "audio"],
                    ideation_mode="diverge",
                )
            )
            self.assertEqual(sess.boundary.lead_pillars, ["gameplay", "narrative", "art", "audio"])

            expected_modes = {
                "gameplay": ("primary_modifier", True),
                "narrative": ("facet_weave", False),
                "art": ("base_expression", True),
                "audio": ("bed_accent", True),
            }
            for p_name in ("gameplay", "narrative", "art", "audio"):
                ps = sess.pillar_states[sess.active_pillar_index]
                self.assertEqual(ps.pillar, p_name)
                greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard][:2]
                for c in greens:
                    sess = d_eng.step1_tray_add("four-pillar-fusion", card_id=c.card_id)
                # 故意指定第 2 张为主卡，验证 primary_card_id 生效（叙事维度除外）
                sess, fres = d_eng.step1_tray_fuse(
                    "four-pillar-fusion",
                    card_ids=[greens[0].card_id, greens[1].card_id],
                    primary_card_id=greens[1].card_id,
                )
                exp_mode, req_pri = expected_modes[p_name]
                self.assertEqual(fres.fusion_mode, exp_mode)
                if req_pri:
                    self.assertEqual(fres.primary_card_id, greens[1].card_id)
                    self.assertEqual(fres.selected_card_ids[0], greens[1].card_id)
                else:
                    self.assertIsNone(fres.primary_card_id)
                self.assertTrue(fres.synthesized_title)
                self.assertTrue(fres.synthesized_pitch)
                self.assertEqual(len(fres.role_breakdown), 2)
                sess = d_eng.step1_tray_commit(
                    "four-pillar-fusion",
                    card_ids=[greens[0].card_id, greens[1].card_id],
                    primary_card_id=greens[1].card_id,
                )

            # Step 2 冻结 → Step 3 填肉 → 故意注入占位词/HOW 黑名单 → 验证 Step 4 一键自动修复打通
            for p in list(sess.step2.pile_a_proposals):
                sess = d_eng.step2_decide_pile_a("four-pillar-fusion", proposal_id=p.proposal_id, action="ACCEPT")
            for c in list(sess.step2.pile_b_conflicts):
                sess = d_eng.step2_resolve_pile_b("four-pillar-fusion", conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
            sess = d_eng.step2_merge_and_verify("four-pillar-fusion")
            sess = d_eng.step3_run_tree_fill("four-pillar-fusion")

            first_sf = next(iter(sess.step3.system_fills.values()))
            first_sf.core_rules = "TBD，使用 Godot Rigidbody2D 实现"
            from deliberation.step3_tree_fill import tree_reduce
            tree_reduce(sess.boundary, sess.step2.frozen_skeleton, sess.step3)
            d_eng.store.save_session(sess)
            sess, rep_bad = d_eng.step4_run_audit("four-pillar-fusion")
            self.assertFalse(rep_bad.passed)
            self.assertTrue(len(rep_bad.issues) >= 1)

            sess, rep_fixed = d_eng.step4_auto_fix("four-pillar-fusion")
            self.assertTrue(rep_fixed.passed, f"Expected auto-fix to pass, got issues: {rep_fixed.issues}")

    def test_live_discussion_stream_and_replay_history(self):
        from deliberation.live_chat import synthesize_discussion_from_session
        from deliberation.schemas import Step0FormInput

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), ROOT)
            d_cfg.update(state_root=str(root / "delib"), memory_root=str(root / "mem"), handoff_root=str(root / "handoff"))
            d_eng = DeliberationEngine(d_cfg, base_dir=ROOT, force_mock=True)

            stream_id = "stream-test-live-01"
            sub_q = d_eng.store.subscribe_live(stream_id)
            try:
                sess = d_eng.create_project(
                    Step0FormInput(
                        project_id="live-chat-demo",
                        project_name="实况圆桌演示",
                        input_mode="form",
                        scope_tier="indie_stylized_2d",
                        seed_idea="把加班打卡做成反重力跳台解谜游戏",
                        lead_pillars=["gameplay", "narrative"],
                        ideation_mode="diverge",
                    ),
                    stream_id=stream_id,
                )
                sess = d_eng.step1_reroll("live-chat-demo", stream_id=stream_id)
                ps = sess.pillar_states[sess.active_pillar_index]
                greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard][:2]
                for c in greens:
                    sess = d_eng.step1_tray_add("live-chat-demo", card_id=c.card_id)
                sess = d_eng.step1_tray_commit("live-chat-demo", card_ids=[c.card_id for c in greens], stream_id=stream_id)
                ps2 = sess.pillar_states[sess.active_pillar_index]
                greens2 = [c for c in ps2.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard][:2]
                for c in greens2:
                    sess = d_eng.step1_tray_add("live-chat-demo", card_id=c.card_id)
                sess = d_eng.step1_tray_commit("live-chat-demo", card_ids=[c.card_id for c in greens2], stream_id=stream_id)

                for p in list(sess.step2.pile_a_proposals):
                    sess = d_eng.step2_decide_pile_a("live-chat-demo", proposal_id=p.proposal_id, action="ACCEPT")
                for c in list(sess.step2.pile_b_conflicts):
                    sess = d_eng.step2_resolve_pile_b(
                        "live-chat-demo", conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY", stream_id=stream_id
                    )
                sess = d_eng.step2_merge_and_verify("live-chat-demo", stream_id=stream_id)
                sess = d_eng.step3_run_tree_fill("live-chat-demo", stream_id=stream_id)
                sess, _ = d_eng.step4_run_audit("live-chat-demo", stream_id=stream_id)
            finally:
                events = []
                while not sub_q.empty():
                    events.append(sub_q.get_nowait())
                d_eng.store.unsubscribe_live(stream_id, sub_q)

            kinds = {ev["kind"] for ev in events}
            self.assertTrue({"phase", "typing", "message", "done"}.issubset(kinds), f"Unexpected kinds: {kinds}")
            msg_events = [ev for ev in events if ev["kind"] == "message"]
            steps_seen = {ev["step"] for ev in msg_events}
            self.assertTrue({"step0", "step1", "step2", "step3", "step4"}.issubset(steps_seen), f"Expected steps 0..4 in messages, got {steps_seen}")
            speakers_seen = {ev["speaker_key"] for ev in msg_events}
            self.assertIn("lead_designer", speakers_seen)
            self.assertIn("post_write_auditor", speakers_seen)

            history = d_eng.get_discussion_history("live-chat-demo")
            self.assertGreaterEqual(len(history), 8)
            self.assertTrue(any(m.get("step") == "step0" for m in history))
            self.assertTrue(any(m.get("step") == "step4" for m in history))

            # 老项目无 discussion_chat.jsonl 时自动合成可复现讨论记录
            synthesized = synthesize_discussion_from_session(sess)
            self.assertGreaterEqual(len(synthesized), 5)
            self.assertTrue(all(m.get("speaker_name") and m.get("text") for m in synthesized))


if __name__ == "__main__":
    unittest.main()

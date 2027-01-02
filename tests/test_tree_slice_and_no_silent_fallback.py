from __future__ import annotations

import copy
import json
import math
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

from deliberation.schemas import DeliverableDraft
from execution_plane._service_produce import (
    _collect_style_anchor_reference,
    _inspect_wav_telemetry,
)
from orchestrator import architecture_planner as ap
from orchestrator.dag_builder import (
    apply_art_anchor_dependencies,
    build_task_graph,
    tree_lca_distance,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.scenario_runner import _expected_state_matches
from se_contracts.schemas import OrchestratorError, TaskKind, TaskRecord

FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"


class _FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def call_json(self, sys_prompt, user_prompt, **kwargs):
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        resp = self.responses[idx]
        if isinstance(resp, Exception):
            raise resp
        return resp, 100, 200, 0.001


def _write_pcm_wav(
    path: Path,
    *,
    sample_rate: int = 8000,
    duration_sec: float = 0.2,
    leading_silence_sec: float = 0.0,
    amplitude: float = 0.5,
) -> None:
    n_total = int(sample_rate * duration_sec)
    n_sil = int(sample_rate * leading_silence_sec)
    frames = []
    for i in range(n_total):
        if i < n_sil or amplitude <= 0:
            sample = 0
        else:
            sample = int(32767 * amplitude * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate)))
        frames.append(struct.pack("<h", max(-32768, min(32767, sample))))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(frames))


class ScenarioNumericComparatorTests(unittest.TestCase):
    def test_python_comparator_matching(self):
        self.assertTrue(_expected_state_matches(1.25, ">1.0"))
        self.assertFalse(_expected_state_matches(1.25, ">2.0"))
        self.assertFalse(_expected_state_matches(1.0, ">1.0"))
        self.assertTrue(_expected_state_matches(2, ">=2"))
        self.assertTrue(_expected_state_matches(2.5, ">=2"))
        self.assertFalse(_expected_state_matches(1.99, ">=2"))
        self.assertTrue(_expected_state_matches(0.2, "0.15~0.35"))
        self.assertFalse(_expected_state_matches(0.5, "0.15~0.35"))
        self.assertTrue(_expected_state_matches(10, "0..10"))
        self.assertTrue(_expected_state_matches(3, "<=3"))
        self.assertTrue(_expected_state_matches(1, "!=0"))
        self.assertTrue(_expected_state_matches(2.0, "==2"))
        self.assertTrue(_expected_state_matches("1.25", ">1.0"))
        self.assertFalse(_expected_state_matches(True, ">0"))
        # Exact literals preserved
        self.assertTrue(_expected_state_matches(1.25, 1.25))
        self.assertFalse(_expected_state_matches("1.25", 1.25))
        self.assertFalse(_expected_state_matches("1.25", 1.0))
        self.assertTrue(_expected_state_matches("won", "won"))
        self.assertTrue(_expected_state_matches(True, True))
        self.assertFalse(_expected_state_matches(True, 1))

    def test_node_scenario_replay_comparator_matching(self):
        mjs_url = (ROOT / "se_contracts" / "templates" / "scenario_replay.mjs").resolve().as_uri()
        script = f"""
import {{ evaluateScenario }} from {json.dumps(mjs_url)};
const impl = {{
  states: ["ST_MULTIPLIER", "ST_LEVEL", "ST_RATIO", "ST_FLAG"],
  events: [],
  inputs: ["IN_ACT"],
  transitions: [
    {{ on_input: "IN_ACT", set_state: {{ ST_MULTIPLIER: 1.25, ST_LEVEL: 2, ST_RATIO: 0.2, ST_FLAG: true }} }}
  ]
}};
const makeScen = (finalState) => ({{
  scenario_id: "SC-TEST",
  req_id: "SYS-002",
  covers: ["AC-1"],
  initial_state: {{ ST_MULTIPLIER: 1.0, ST_LEVEL: 0, ST_RATIO: 0.0, ST_FLAG: false }},
  steps: [{{ frame: 1, actions: [{{ input: "IN_ACT" }}] }}],
  expect: {{ final_state: finalState, events_include: [], events_exclude: [] }}
}});
const ok = evaluateScenario(makeScen({{ ST_MULTIPLIER: ">1.0", ST_LEVEL: ">=2", ST_RATIO: "0.15~0.35", ST_FLAG: true }}), impl);
const bad = evaluateScenario(makeScen({{ ST_MULTIPLIER: ">2.0" }}), impl);
const boolReject = evaluateScenario(makeScen({{ ST_FLAG: ">0" }}), impl);
console.log(JSON.stringify({{ okPassed: ok.passed, okErrors: ok.errors, badPassed: bad.passed, boolPassed: boolReject.passed }}));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertTrue(out["okPassed"], out["okErrors"])
        self.assertFalse(out["badPassed"])
        self.assertFalse(out["boolPassed"])


class DeliverableDraftValidatorTests(unittest.TestCase):
    def test_normalizes_list_and_dict_acceptance_criteria(self):
        draft = DeliverableDraft(
            req_id="AUD-001",
            discipline="audio",
            tree_path="WORLD/ACT1/SCN-01",
            title="背景音乐",
            linked_gdd_ref="GDD-M01",
            acceptance_criteria=[
                ["HARD", "背景音乐应在进入场景后淡入"],
                ["TARGET range=5~10s", "节奏变化平滑"],
                {"strength": "ADVISORY", "text": "可叠加轻微风声"},
                "[HARD] 原生字符串保持不变",
            ],
        )
        self.assertEqual(
            draft.acceptance_criteria,
            [
                "[HARD] 背景音乐应在进入场景后淡入",
                "[TARGET range=5~10s] 节奏变化平滑",
                "[ADVISORY] 可叠加轻微风声",
                "[HARD] 原生字符串保持不变",
            ],
        )


class NoSilentFallbackArchitectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = load_handoff_bundle(FIXTURE_V2)
        graph = build_task_graph(cls.bundle)
        cls.baseline = {t.task_id: t for t in graph.tasks}
        cls.plan0 = ap.deterministic_plan(cls.bundle, cls.baseline)

    def test_default_fallback_policy_is_error(self):
        self.assertEqual(ap.DEFAULT_ARCHITECT_CONFIG["fallback"], "error")

    def test_api_mode_raises_err_arch_plan_failed_instead_of_silent_fallback(self):
        cfg = {
            "dag_architect": {
                "enabled": True,
                "mode": "api",
                "provider": "fake",
                "model": "fake-arch",
                "max_repair_rounds": 1,
                "max_attempts": 1,
            }
        }
        client = _FakeClient([RuntimeError("gateway 502")])
        with self.assertRaises(OrchestratorError) as ctx:
            ap.plan_architecture(self.bundle, self.baseline, config=cfg, client=client, is_mock=False)
        self.assertEqual(ctx.exception.code, "ERR_ARCH_PLAN_FAILED")
        self.assertTrue(ctx.exception.details.get("fallback_disabled"))

    def test_deterministic_mode_and_explicit_fallback_override_still_work(self):
        det_res = ap.plan_architecture(
            self.bundle,
            self.baseline,
            config={"dag_architect": {"enabled": False, "mode": "deterministic"}},
        )
        self.assertEqual(det_res.source, "deterministic")

        fb_cfg = {
            "dag_architect": {
                "enabled": True,
                "mode": "api",
                "provider": "fake",
                "model": "fake-arch",
                "fallback": "deterministic",
                "max_repair_rounds": 0,
            }
        }
        fb_res = ap.plan_architecture(
            self.bundle,
            self.baseline,
            config=fb_cfg,
            client=_FakeClient([RuntimeError("network down")]),
            is_mock=False,
        )
        self.assertEqual(fb_res.source, "deterministic_fallback")

    def test_api_mode_retries_via_model_pool_failover(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_pool = Path(tmp) / "_model_pool.json"
            fake_pool.write_text("{}", encoding="utf-8")

            class _FakePoolStore:
                def __init__(self, path, auto_discover=False):
                    self.models = [{"id": "prov::backup-arch", "model": "backup-arch", "provider": "prov"}]

                def failover_failed_model(self, **kwargs):
                    return {
                        "switched": True,
                        "new_model_id": "prov::backup-arch",
                        "new_model": "backup-arch",
                        "new_provider": "prov",
                    }

            clients = [
                _FakeClient([RuntimeError("429 rate limit")]),
                _FakeClient([copy.deepcopy(self.plan0)]),
            ]
            cfg = {
                "dag_architect": {
                    "enabled": True,
                    "mode": "api",
                    "provider": "prov",
                    "model": "primary-arch",
                    "api_key": "test-key",
                    "max_repair_rounds": 0,
                }
            }
            with (
                patch.object(ap, "_find_model_pool_path", return_value=fake_pool),
                patch.object(ap, "_build_client", side_effect=clients),
                patch("model_library.ModelPoolStore", _FakePoolStore),
            ):
                res = ap.plan_architecture(self.bundle, self.baseline, config=cfg, client=None, is_mock=False)
            self.assertEqual(res.source, "llm")
            self.assertEqual(res.meta["model"], "backup-arch")

    def test_build_arch_context_includes_tree_path_and_target_dev_hours(self):
        bundle = self.bundle.model_copy(deep=True)
        bundle.system_requirements.stage_deliverables[0].tree_path = "WORLD/REG-A/SCN-01"
        bundle.system_requirements.global_constraints["target_dev_hours"] = 24
        ctx = ap.build_arch_context(bundle, self.baseline)
        self.assertEqual(ctx.get("target_dev_hours"), 24.0)
        first_sys = next(t for t in ctx["tasks"] if t["task_id"] == bundle.system_requirements.stage_deliverables[0].req_id)
        self.assertEqual(first_sys["tree_path"], "WORLD/REG-A/SCN-01")


class TreeSliceAndLcaTests(unittest.TestCase):
    def test_tree_lca_distance(self):
        self.assertEqual(tree_lca_distance("WORLD/REG-MILL/SCN-FLOOR", "WORLD/REG-MILL/SCN-FLOOR"), 0)
        self.assertEqual(tree_lca_distance("WORLD/REG-MILL/SCN-FLOOR", "WORLD/REG-MILL/SCN-ROOF"), 2)
        self.assertEqual(tree_lca_distance("WORLD/REG-MILL/SCN-FLOOR", "ART/COMMON/UI"), 6)
        self.assertEqual(tree_lca_distance("", "WORLD/REG-MILL/SCN-FLOOR"), 99)

    def test_split_oversized_modules_preserves_same_scene_vertical_slices(self):
        modules = [{
            "module_id": "M01",
            "title": "大模块",
            "gdd_ref": "GDD-M01",
            "task_ids": [
                "SYS-A", "NAR-A", "ART-A", "AUD-A",
                "SYS-B", "NAR-B", "ART-B", "AUD-B",
            ],
        }]
        tasks = [
            {"task_id": "SYS-A", "kind": "SYS", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-A"},
            {"task_id": "NAR-A", "kind": "NAR", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-A"},
            {"task_id": "ART-A", "kind": "ART", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-A"},
            {"task_id": "AUD-A", "kind": "AUD", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-A"},
            {"task_id": "SYS-B", "kind": "SYS", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-B"},
            {"task_id": "NAR-B", "kind": "NAR", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-B"},
            {"task_id": "ART-B", "kind": "ART", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-B"},
            {"task_id": "AUD-B", "kind": "AUD", "module_id": "M01", "tree_path": "WORLD/ACT1/SCN-B"},
        ]
        split, warnings = ap._split_oversized_modules(modules, tasks, max_tasks=6)
        self.assertEqual(len(split), 2)
        self.assertEqual(set(split[0]["task_ids"]), {"SYS-A", "NAR-A", "ART-A", "AUD-A"})
        self.assertEqual(set(split[1]["task_ids"]), {"SYS-B", "NAR-B", "ART-B", "AUD-B"})
        self.assertTrue(any("树路径垂直切片" in w for w in warnings))

    def test_apply_art_anchor_dependencies_wires_shared_anchor(self):
        anchor_d = SimpleNamespace(req_id="ART-HERO-BASE", tree_path="SHARED/CHAR/HERO", reuse_group="CHAR_HERO")
        child_d = SimpleNamespace(req_id="ART-HERO-WALK", tree_path="WORLD/ACT1/SCN-HERO", reuse_group="CHAR_HERO")
        other_d = SimpleNamespace(req_id="ART-TREE-BG", tree_path="WORLD/ACT2/SCN-FOREST", reuse_group="BG_FOREST")
        fake_bundle = SimpleNamespace(art_requirements=SimpleNamespace(stage_deliverables=[anchor_d, child_d, other_d]))
        tasks = [
            TaskRecord(task_id="TECH-001", title="tech", kind=TaskKind.TECH, dev_stage="DEV_STAGE_1", role="ROLE_TECH_LEAD"),
            TaskRecord(task_id="ART-HERO-BASE", title="hero base", kind=TaskKind.ART, dev_stage="DEV_STAGE_2", role="ROLE_ART_2D", req_id="ART-HERO-BASE", depends_on=["TECH-001"]),
            TaskRecord(task_id="ART-HERO-WALK", title="hero walk", kind=TaskKind.ART, dev_stage="DEV_STAGE_2", role="ROLE_ART_2D", req_id="ART-HERO-WALK", depends_on=["TECH-001"]),
            TaskRecord(task_id="ART-TREE-BG", title="tree bg", kind=TaskKind.ART, dev_stage="DEV_STAGE_2", role="ROLE_ART_2D", req_id="ART-TREE-BG", depends_on=["TECH-001"]),
        ]
        added = apply_art_anchor_dependencies(tasks, fake_bundle)
        self.assertEqual(added, [("ART-HERO-BASE", "ART-HERO-WALK")])
        by_id = {t.task_id: t for t in tasks}
        self.assertIn("ART-HERO-BASE", by_id["ART-HERO-WALK"].depends_on)
        self.assertNotIn("ART-HERO-BASE", by_id["ART-TREE-BG"].depends_on)


class StyleAnchorAndWavTelemetryTests(unittest.TestCase):
    def test_style_anchor_reference_absent_repo_and_extraction(self):
        self.assertIsNone(_collect_style_anchor_reference(None, current_task_id="ART-002"))
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertIsNone(_collect_style_anchor_reference(repo, current_task_id="ART-002"))
            anchor_dir = repo / "game" / "assets" / "art" / "art-sys-001"
            anchor_dir.mkdir(parents=True)
            (anchor_dir / "index.yaml").write_text("reuse_group: CHAR_HERO\nstyle: ink\n", encoding="utf-8")
            (anchor_dir / "hero.svg").write_text(
                '<svg viewBox="0 0 64 64"><circle cx="32" cy="32" r="16" fill="#2B3A42" stroke="#F0E6D2" stroke-width="2"/></svg>',
                encoding="utf-8",
            )
            ref = _collect_style_anchor_reference(
                repo,
                current_task_id="art-002",
                reuse_group="CHAR_HERO",
                tree_path="WORLD/ACT1/SCN-01",
            )
            self.assertIsNotNone(ref)
            self.assertEqual(ref["match_reason"], "reuse_group")
            self.assertIn("#2B3A42", ref["svg_palette"])
            self.assertIn("2", ref["svg_stroke_widths"])
            self.assertIn("0 0 64 64", ref["svg_viewboxes"])
            self.assertLessEqual(len(json.dumps(ref, ensure_ascii=False).encode("utf-8")), 4096)

    def test_wav_telemetry_good_late_onset_silent_and_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.wav"
            late = root / "late.wav"
            silent = root / "silent.wav"
            corrupt = root / "corrupt.wav"
            _write_pcm_wav(good, duration_sec=0.2, leading_silence_sec=0.01, amplitude=0.5)
            _write_pcm_wav(late, duration_sec=0.4, leading_silence_sec=0.2, amplitude=0.5)
            _write_pcm_wav(silent, duration_sec=0.2, leading_silence_sec=0.0, amplitude=0.0)
            corrupt.write_bytes(b"not a wav")

            tel_good = _inspect_wav_telemetry([{"path": "good.wav"}], root)
            self.assertTrue(tel_good["passed"])
            self.assertEqual(tel_good["warnings"], [])
            self.assertLessEqual(tel_good["files"][0]["onset_silence_ms"], 150.0)

            tel_late = _inspect_wav_telemetry([{"path": "late.wav"}], root)
            self.assertTrue(tel_late["passed"])
            self.assertTrue(any("leading_silence_high" in w for w in tel_late["warnings"]))

            tel_bad = _inspect_wav_telemetry([{"path": "silent.wav"}, {"path": "corrupt.wav"}], root)
            self.assertFalse(tel_bad["passed"])
            self.assertTrue(any("silent_waveform" in w for w in tel_bad["warnings"]))
            self.assertTrue(any("invalid_wav_header" in w for w in tel_bad["warnings"]))


if __name__ == "__main__":
    unittest.main()

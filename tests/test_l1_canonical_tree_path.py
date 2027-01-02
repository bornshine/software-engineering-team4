from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import DeliberationStage, Step0FormInput
from deliberation.step2_skeleton import merge_and_verify_skeleton, resolve_pile_b_conflict
from deliberation.step3_tree_fill import (
    ALL_DISCIPLINES,
    CANONICAL_TREE_PATH_RULE,
    CANONICAL_TREE_PREFIXES,
    is_canonical_tree_path,
    normalize_canonical_tree_path,
    run_step3_tree_fill,
)
from deliberation.step4_auditor import run_step4_audit
from orchestrator.dag_builder import _ANCHOR_ART_PREFIXES, apply_art_anchor_dependencies
from se_contracts.schemas import TaskKind, TaskRecord

REPO_ROOT = Path(__file__).resolve().parents[1]

_PROGRESS_KEYS = {
    "phase",
    "phase_label",
    "systems_done",
    "systems_total",
    "scenes_done",
    "scenes_total",
    "matrix_done",
    "copywriting_done",
    "echoes_done",
    "echoes_total",
    "completed_units",
    "total_units",
    "percent",
    "current_label",
    "active_workers",
}


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _advance_to_step2_frozen(eng: DeliberationEngine, project_id: str = "canon-test"):
    sess = eng.create_project(
        Step0FormInput(
            project_id=project_id,
            input_mode="form",
            seed_idea="恶龙打工记：被削薪的社畜勇者帮恶龙打理地下城账房，在克扣与绩效之间通关",
            negatives=["禁写实3D重资产"],
            scope_tier="indie_stylized_2d",
            lead_pillars=["narrative", "gameplay"],
            ideation_mode="diverge",
        )
    )
    for _ in range(2):
        ps = sess.pillar_states[sess.active_pillar_index]
        greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard]
        sess, res = eng.step1_check_fusion(
            project_id,
            main_card_id=greens[0].card_id,
            sub_card_ids=[greens[1].card_id],
        )
        assert res.overall == "COMPATIBLE"
        sess = eng.step1_confirm_pillar(project_id)
    assert sess.stage == DeliberationStage.STEP2_SKELETON_REVIEW
    for p in list(sess.step2.pile_a_proposals):
        sess = eng.step2_decide_pile_a(project_id, proposal_id=p.proposal_id, action="ACCEPT")
    for c in list(sess.step2.pile_b_conflicts):
        resolve_pile_b_conflict(
            sess.step2,
            sess.adr_entries,
            sess.boundary,
            eng.registry,
            conflict_id=c.conflict_id,
            preferred_exit="COMPROMISE_THIRD_WAY",
        )
    _diff, frozen = merge_and_verify_skeleton(
        sess.step2, sess.adr_entries, eng.registry, boundary=sess.boundary
    )
    assert frozen and sess.step2.frozen_skeleton is not None
    return sess


class TestL1CanonicalTreePath(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="l1_canon_tp_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_constants_and_is_canonical(self) -> None:
        self.assertEqual(
            CANONICAL_TREE_PREFIXES,
            ("SHARED/CHAR/", "SHARED/UI/", "SHARED/AUDIO/", "WORLD/", "SYSTEMS/"),
        )
        self.assertIn("SHARED/CHAR/", CANONICAL_TREE_PATH_RULE)
        self.assertIn("SHARED/UI/", CANONICAL_TREE_PATH_RULE)
        self.assertIn("SHARED/AUDIO/", CANONICAL_TREE_PATH_RULE)
        self.assertIn("WORLD/", CANONICAL_TREE_PATH_RULE)
        self.assertIn("SYSTEMS/", CANONICAL_TREE_PATH_RULE)

        for good in (
            "SHARED/CHAR/HERO",
            "SHARED/UI/HUD-BAR",
            "SHARED/AUDIO/SFX-HIT",
            "WORLD/RGN-01/SCN-01",
            "WORLD/RGN-01",
            "SYSTEMS/SYS-001",
        ):
            self.assertTrue(is_canonical_tree_path(good), f"expected canonical: {good}")

        for bad in (
            "",
            "SHARED/CHAR/",
            "SHARED/CHAR",
            "SHARED/ART/UI",
            "ART/COMMON/UI",
            "AUDIO/COMMON/SFX",
            "SYSTEMS\\SYS-001",
            "shared/ui/hud",
            "WORLD//SCN-01",
            "/WORLD/RGN-01/SCN-01",
        ):
            self.assertFalse(is_canonical_tree_path(bad), f"expected non-canonical: {bad}")

    def test_normalize_all_patterns(self) -> None:
        cases = [
            # Already canonical (with casing normalization)
            ("shared/char/hero-01", {"discipline": "art"}, "SHARED/CHAR/hero-01"),
            ("shared/ui/hud-bar", {"discipline": "art"}, "SHARED/UI/hud-bar"),
            ("shared/audio/master", {"discipline": "audio"}, "SHARED/AUDIO/master"),
            ("world/rgn-01/scn-01", {"discipline": "narrative"}, "WORLD/rgn-01/scn-01"),
            ("systems/sys-001", {"discipline": "system"}, "SYSTEMS/sys-001"),
            # Windows backslashes / duplicate slashes
            ("SYSTEMS\\\\SYS-001", {"discipline": "system"}, "SYSTEMS/SYS-001"),
            ("/WORLD//RGN-01/SCN-01/", {"discipline": "art"}, "WORLD/RGN-01/SCN-01"),
            # Trailing discipline tag on WORLD scene stripped for cross-discipline alignment
            (
                "WORLD/RGN-01/SCN-01/ART",
                {"discipline": "art", "default_path": "WORLD/RGN-01/SCN-01"},
                "WORLD/RGN-01/SCN-01",
            ),
            (
                "WORLD/RGN-01/SCN-01/AUDIO",
                {"discipline": "audio", "default_path": "WORLD/RGN-01/SCN-01"},
                "WORLD/RGN-01/SCN-01",
            ),
            (
                "WORLD/RGN-01/SCN-01/NARRATIVE",
                {"discipline": "narrative", "default_path": "WORLD/RGN-01/SCN-01"},
                "WORLD/RGN-01/SCN-01",
            ),
            # Legacy messy paths
            ("ART/COMMON/UI", {"discipline": "art"}, "SHARED/UI/UI"),
            ("SHARED/ART/HERO-DRAGON", {"discipline": "art"}, "SHARED/CHAR/HERO-DRAGON"),
            ("SHARED/ART/SYS-004", {"discipline": "art"}, "SHARED/UI/SYS-004"),
            ("SHARED/ART/SYS-004", {"discipline": "art", "title": "主角立绘"}, "SHARED/CHAR/SYS-004"),
            ("SHARED/ART/CHARGE-BAR", {"discipline": "art", "title": "蓄力条"}, "SHARED/UI/CHARGE-BAR"),
            ("AUDIO/COMMON/SFX", {"discipline": "audio"}, "SHARED/AUDIO/SFX"),
            ("SHARED/SFX/CLICK", {"discipline": "audio"}, "SHARED/AUDIO/CLICK"),
            ("SHARED/BGM/MAIN", {"discipline": "audio"}, "SHARED/AUDIO/MAIN"),
            ("COPY/GUIDE", {"discipline": "narrative"}, "SHARED/UI/COPY-GUIDE"),
            ("SHARED/NARRATIVE/HERO-BIO", {"discipline": "narrative"}, "SHARED/CHAR/HERO-BIO"),
            ("SHARED/NARRATIVE/UI-TERMS", {"discipline": "narrative"}, "SHARED/UI/UI-TERMS"),
            # Common art/audio/narrative deliverables emitted under SYSTEMS/*
            ("SYSTEMS/SYS-007/UI-ART", {"discipline": "art"}, "SHARED/UI/UI-ART"),
            ("SYSTEMS/SYS-007", {"discipline": "audio", "req_id": "AUD-007"}, "SHARED/AUDIO/SYS-007"),
            (
                "SYSTEMS/SYS-007",
                {"discipline": "art", "req_id": "ART-007", "reuse_group": "HERO_DRAGON"},
                "SHARED/CHAR/HERO_DRAGON",
            ),
            (
                "SYSTEMS/SYS-001",
                {"discipline": "narrative", "req_id": "NAR-COPY-GUIDE"},
                "SHARED/UI/COPY-GUIDE",
            ),
            # Empty / unprefixed
            (
                "",
                {"discipline": "narrative", "default_path": "WORLD/RGN-01/SCN-01"},
                "WORLD/RGN-01/SCN-01",
            ),
            ("HUD-BAR", {"discipline": "art", "req_id": "ART-HUD"}, "SHARED/UI/HUD-BAR"),
            ("SYS-009", {"discipline": "system", "req_id": "SYS-009"}, "SYSTEMS/SYS-009"),
            ("WRONG/PLACE", {"discipline": "system", "req_id": "SYS-002"}, "SYSTEMS/SYS-002"),
        ]
        for raw, kwargs, expected in cases:
            with self.subTest(raw=raw, kwargs=kwargs):
                got = normalize_canonical_tree_path(raw, **kwargs)
                self.assertEqual(got, expected)
                self.assertTrue(is_canonical_tree_path(got), f"normalized path invalid: {got}")

    def test_step3_canonical_paths_and_progress_and_step4_audit(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _advance_to_step2_frozen(eng)
        assert sess.boundary is not None
        assert sess.step2.frozen_skeleton is not None

        snapshots: List[Dict[str, Any]] = []
        step3 = run_step3_tree_fill(
            sess.boundary,
            sess.step2.frozen_skeleton,
            sess.canon_entries,
            eng.registry,
            on_progress=snapshots.append,
        )

        # 1. All deliverables across all 4 tables are strictly canonical
        total_delivs = 0
        for disc in ALL_DISCIPLINES:
            tbl = step3.reduced_requirements[disc]
            for item in tbl["stage_deliverables"]:
                total_delivs += 1
                tp = item["tree_path"]
                self.assertTrue(
                    is_canonical_tree_path(tp),
                    f"{disc} {item['req_id']} has non-canonical tree_path: {tp}",
                )
                if disc == "system":
                    self.assertTrue(tp.startswith("SYSTEMS/"), f"system path must start with SYSTEMS/: {tp}")
        self.assertGreater(total_delivs, 0)

        # 2. Progress snapshots cover ordered phases and reach 100%
        self.assertGreaterEqual(len(snapshots), 5)
        for snap in snapshots:
            self.assertEqual(set(snap.keys()), _PROGRESS_KEYS)
            self.assertGreaterEqual(snap["percent"], 0)
            self.assertLessEqual(snap["percent"], 100)
            self.assertLessEqual(len(snap["active_workers"]), 8)

        phase_order: List[str] = []
        for snap in snapshots:
            if not phase_order or phase_order[-1] != snap["phase"]:
                phase_order.append(snap["phase"])
        self.assertEqual(phase_order, ["filling", "copywriting", "reducing", "echoes", "done"])

        last = snapshots[-1]
        self.assertEqual(last["percent"], 100)
        self.assertEqual(last["systems_done"], len(sess.step2.frozen_skeleton.systems))
        expected_scenes = sum(len(r.leaves) for r in sess.step2.frozen_skeleton.world_regions)
        self.assertEqual(last["scenes_done"], expected_scenes)
        self.assertTrue(last["matrix_done"])
        self.assertTrue(last["copywriting_done"])
        self.assertEqual(last["echoes_done"], len(ALL_DISCIPLINES))
        self.assertEqual(last["echoes_total"], len(ALL_DISCIPLINES))
        self.assertEqual(last["completed_units"], last["total_units"])
        self.assertEqual(last["active_workers"], [])

        # 3. Step 4 clean audit reports tree_path_canonical == True
        clean_report = run_step4_audit(
            sess.boundary,
            sess.step2.frozen_skeleton,
            step3,
            sess.canon_entries,
            sess.backlog_ideas,
            eng.registry,
        )
        self.assertTrue(clean_report.mechanical_checks["tree_path_canonical"])
        self.assertEqual(
            [i for i in clean_report.issues if i.code == "TREE_PATH_NON_CANONICAL"],
            [],
        )

        # 4. Inject non-canonical path -> WARNING only, suggested_fix canonical, passed unaffected
        step3.reduced_requirements["art"]["stage_deliverables"][0]["tree_path"] = "ART/COMMON/UI"
        warn_report = run_step4_audit(
            sess.boundary,
            sess.step2.frozen_skeleton,
            step3,
            sess.canon_entries,
            sess.backlog_ideas,
            eng.registry,
        )
        self.assertFalse(warn_report.mechanical_checks["tree_path_canonical"])
        self.assertEqual(warn_report.passed, clean_report.passed)
        tp_issues = [i for i in warn_report.issues if i.code == "TREE_PATH_NON_CANONICAL"]
        self.assertEqual(len(tp_issues), 1)
        iss = tp_issues[0]
        self.assertEqual(iss.layer, "4A_MECHANICAL")
        self.assertEqual(iss.severity, "WARNING")
        self.assertIn("SHARED/UI/UI", iss.suggested_fix)

    def test_progress_callback_errors_do_not_break_step3(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _advance_to_step2_frozen(eng, project_id="canon-err-cb")
        assert sess.boundary is not None
        assert sess.step2.frozen_skeleton is not None

        def _boom(_payload: Dict[str, Any]) -> None:
            raise RuntimeError("callback failure")

        step3 = run_step3_tree_fill(
            sess.boundary,
            sess.step2.frozen_skeleton,
            sess.canon_entries,
            eng.registry,
            on_progress=_boom,
        )
        self.assertTrue(step3.reduced_requirements["system"]["stage_deliverables"])

    def test_dag_builder_shared_ui_anchor_exact_reuse_only(self) -> None:
        self.assertIn("SHARED/UI/", _ANCHOR_ART_PREFIXES)
        anchor_d = SimpleNamespace(req_id="ART-HUD-BASE", tree_path="SHARED/UI/HUD-PANEL", reuse_group="UI_HUD")
        same_rg_d = SimpleNamespace(req_id="ART-HUD-SHOP", tree_path="WORLD/ACT1/SCN-SHOP", reuse_group="UI_HUD")
        stem_only_d = SimpleNamespace(
            req_id="ART-PANEL-MAP", tree_path="WORLD/ACT1/SCN-PANEL", reuse_group="MAP_BG"
        )
        bundle = SimpleNamespace(art_requirements=SimpleNamespace(stage_deliverables=[anchor_d, same_rg_d, stem_only_d]))
        tasks = [
            TaskRecord(task_id="ART-HUD-BASE", title="HUD", kind=TaskKind.ART, dev_stage="DEV_STAGE_2", role="ROLE_ART_DEV", req_id="ART-HUD-BASE", gdd_ref="GDD-M01"),
            TaskRecord(task_id="ART-HUD-SHOP", title="SHOP", kind=TaskKind.ART, dev_stage="DEV_STAGE_2", role="ROLE_ART_DEV", req_id="ART-HUD-SHOP", gdd_ref="GDD-M01"),
            TaskRecord(task_id="ART-PANEL-MAP", title="MAP", kind=TaskKind.ART, dev_stage="DEV_STAGE_2", role="ROLE_ART_DEV", req_id="ART-PANEL-MAP", gdd_ref="GDD-M01"),
        ]
        added = apply_art_anchor_dependencies(tasks, bundle)  # type: ignore[arg-type]
        self.assertEqual(added, [("ART-HUD-BASE", "ART-HUD-SHOP")])


if __name__ == "__main__":
    unittest.main()

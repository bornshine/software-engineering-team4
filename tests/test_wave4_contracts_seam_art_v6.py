"""Wave 4 track W4-1 regression tests (se_contracts shared layer).

Covers:
1. error_catalog entries for Batch B carried-baseline error codes.
2. seam symbol closure excludes platform-managed runtime/harness paths while
   still scanning real business source files.
3. level1 ART F1 (reuse_group/base_frame_id grouping + overlay/background
   cross-object state pairing guard) and F8 (palette alias compatible).
4. QaFinalReport.summary() preserves l2_error.
5. mixed-case contract symbols (ST_Mode/IN_PrimaryFire/EVT_ShotFired/...) are
   recognized/validated consistently while ST_lowercase stays non-contract.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml

from execution_plane.asset_synth import synthesize_svg_bytes
from se_contracts.contract_validator import verified_symbol_waivers
from se_contracts.contracts_builder import (
    STATE_OR_EVENT_RE,
    build_asset_schemas_contract,
    build_state_events_contract,
    extract_explicit_input_id,
)
from se_contracts.context import (
    classify_contract_symbol,
    find_contract_identifiers,
    find_unknown_contract_ids,
    is_contract_identifier,
)
from se_contracts.error_catalog import ERROR_CATALOG, humanize_error
from se_contracts.hashing import compute_file_sha256
from se_contracts.integration import QaFinalReport
from se_contracts.level1 import run_level1_checks
from se_contracts.schemas import (
    ApprovalSignature,
    ArtDeliverable,
    ArtRequirements,
    ArtifactFile,
    ArtifactManifest,
    EventDef,
    InterceptorsPassed,
    Manifest,
    ManifestFileEntry,
    StateDef,
    SystemDeliverable,
    SystemRequirements,
    TaskKind,
)
from se_contracts.seam_runner import (
    _iter_merged_code_files,
    run_seam_symbol_closure,
)
from se_contracts.handoff import load_handoff_bundle

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PALETTE = ["#2B1B3D", "#E8C547", "#D94E4E", "#F4EFE6", "#5E8C61"]


def _svg(w: int, h: int, body: str, title: str = "x") -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'viewBox="0 0 {w} {h}"><title>{title}</title>{body}</svg>'
    )


def _art_env(art_item, palette_key="color_palette"):
    art_req = ArtRequirements(
        schema_version="art_requirements/v1.1",
        discipline="art",
        milestone_scope="MVP",
        global_constraints={
            palette_key: {f"c{i}": c for i, c in enumerate(PALETTE)}
        },
        stage_deliverables=[art_item],
    )
    task = SimpleNamespace(
        task_id="ART-001",
        title="美术任务",
        kind=TaskKind.ART,
        req_id="ART-001",
        gdd_ref="GDD-M01",
        writable_paths=["game/assets/art/art-001/"],
        role="ROLE_ART_2D",
        depends_on=[],
    )
    session = SimpleNamespace(
        project_id="w4-test",
        spec_version="v1.0.0",
        asset_schemas=build_asset_schemas_contract(),
        contract_sha256={"asset_schemas": "schema-sha"},
        state_events=None,
        tasks={"ART-001": task},
        tech_profile=None,
    )
    bundle = SimpleNamespace(
        art_requirements=art_req,
        manifest=SimpleNamespace(spec_version="v1.0.0", files=[]),
    )
    return session, bundle, task


def _run_art_l1(root: Path, session, bundle, task, items, svg_files):
    scope = "game/assets/art/art-001/"
    art_dir = root / scope
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "index.yaml").write_text(
        yaml.safe_dump({"items": items}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    paths = ["index.yaml"]
    for name, content in svg_files.items():
        (art_dir / name).write_text(content, encoding="utf-8")
        paths.append(name)
    manifest = ArtifactManifest(
        task_id="ART-001",
        attempt=1,
        files=[
            ArtifactFile(path=f"{scope}{name}", sha256=compute_file_sha256(art_dir / name))
            for name in paths
        ],
    )
    return run_level1_checks(
        session,
        bundle,
        task,
        manifest,
        root,
        [f.path for f in manifest.files],
        is_mock_mode=False,
    )


class TestErrorCatalogWave4(unittest.TestCase):
    def test_carried_baseline_error_codes_have_human_entries(self):
        for code in (
            "ERR_CARRIED_HASH_MISMATCH",
            "ERR_CARRIED_PATH_CONFLICT",
            "ERR_CARRIED_SCOPE_VIOLATION",
        ):
            entry = ERROR_CATALOG.get(code)
            self.assertIsNotNone(entry, code)
            for field in ("title", "meaning", "action", "layer", "severity"):
                self.assertTrue(str(entry.get(field) or "").strip(), f"{code}.{field}")
            self.assertEqual(entry["layer"], "L3")
            human = humanize_error(code=code)
            self.assertTrue(human["known"], code)
            self.assertTrue(human["title"] and human["meaning"] and human["action"], code)


class TestSeamPlatformManagedExclusion(unittest.TestCase):
    def test_iter_merged_code_files_skips_platform_managed_paths_only(self):
        with tempfile.TemporaryDirectory(prefix="w4-seam-") as tmp:
            root = Path(tmp)
            (root / "game/src/platform").mkdir(parents=True)
            (root / "game/tools").mkdir(parents=True)
            (root / "game/src/modules/m1").mkdir(parents=True)
            (root / "game/scripts").mkdir(parents=True)
            (root / "game/src/tests").mkdir(parents=True)
            (root / "game/src/platform/rule_runtime.mjs").write_text(
                "export const x = 'ST_PLATFORM_GHOST';\n", encoding="utf-8"
            )
            (root / "game/src/platform/html5_media_runtime.mjs").write_text(
                "export const y = 'EVT_PLATFORM_GHOST';\n", encoding="utf-8"
            )
            (root / "game/src/platform/custom_platform_runtime.mjs").write_text(
                "export const z = 'ST_OTHER_PLATFORM';\n", encoding="utf-8"
            )
            (root / "game/tools/rule_runtime.mjs").write_text(
                "export const r = 'ST_TOOL_GHOST';\n", encoding="utf-8"
            )
            (root / "game/tools/scenario_replay.mjs").write_text(
                "export const s = 'ST_REPLAY_GHOST';\n", encoding="utf-8"
            )
            (root / "game/tools/rule_runtime.gd").write_text(
                "const X = 'ST_GD_GHOST'\n", encoding="utf-8"
            )
            (root / "game/tools/scenario_replay.gd").write_text(
                "const Y = 'ST_GD_REPLAY_GHOST'\n", encoding="utf-8"
            )
            (root / "game/src/main.js").write_text(
                "const state = 'ST_WATER_CURSE_STAGE';\n", encoding="utf-8"
            )
            (root / "game/src/modules/m1/index.mjs").write_text(
                "export const ok = true;\n", encoding="utf-8"
            )
            (root / "game/src/tests/skip_me.mjs").write_text(
                "const t = 'ST_TEST_GHOST';\n", encoding="utf-8"
            )
            (root / "game/scripts/player.gd").write_text(
                "extends Node2D\n", encoding="utf-8"
            )
            html5_files = {
                p.relative_to(root).as_posix()
                for p in _iter_merged_code_files(root, "html5-web")
            }
            self.assertEqual(
                html5_files,
                {"game/src/main.js", "game/src/modules/m1/index.mjs"},
            )
            godot_files = {
                p.relative_to(root).as_posix()
                for p in _iter_merged_code_files(root, "godot4-2d")
            }
            self.assertEqual(
                godot_files,
                {
                    "game/src/main.js",
                    "game/src/modules/m1/index.mjs",
                    "game/scripts/player.gd",
                },
            )

    def test_seam_symbol_closure_ignores_platform_ghosts_but_still_catches_business_ghosts(self):
        bundle = load_handoff_bundle(FIXTURE)
        session = SimpleNamespace(
            state_events=None,
            tech_profile=SimpleNamespace(engine_plugin_id="html5-web"),
        )
        with tempfile.TemporaryDirectory(prefix="w4-seam-closure-") as tmp:
            root = Path(tmp)
            (root / "game/src/platform").mkdir(parents=True)
            (root / "game/src/platform/rule_runtime.mjs").write_text(
                "export const platformInternal = 'ST_PLATFORM_INTERNAL';\n"
                "export const mediaInternal = 'EVT_MEDIA_INTERNAL';\n",
                encoding="utf-8",
            )
            (root / "game/src/platform/html5_media_runtime.mjs").write_text(
                "export const media = 'IN_PLATFORM_INTERNAL';\n",
                encoding="utf-8",
            )
            business = root / "game/src/main.js"
            business.parent.mkdir(parents=True, exist_ok=True)
            business.write_text(
                "export const ok = 'ST_WATER_CURSE_STAGE';\n",
                encoding="utf-8",
            )
            ok = run_seam_symbol_closure(
                root, session, bundle, seam_id="SEAM-W4-OK"
            )
            self.assertEqual(ok.result, "PASS", ok.evidence)
            self.assertEqual(ok.evidence["unknown_ids"], [])
            self.assertEqual(ok.evidence["checked_files"], 1)
            business.write_text(
                "export const bad = 'ST_BUSINESS_GHOST';\n"
                "export const mixed = 'EVT_ShotFiredGhost';\n",
                encoding="utf-8",
            )
            bad = run_seam_symbol_closure(
                root, session, bundle, seam_id="SEAM-W4-BAD"
            )
            self.assertEqual(bad.result, "FAIL", bad.evidence)
            hits = {(row["path"], row["identifier"]) for row in bad.evidence["unknown_ids"]}
            self.assertEqual(
                hits,
                {
                    ("game/src/main.js", "ST_BUSINESS_GHOST"),
                    ("game/src/main.js", "EVT_ShotFiredGhost"),
                },
            )


class TestLevel1ArtF1F8(unittest.TestCase):
    def _art_deliverable(self, *, reuse_group="REG-001-LAMP"):
        return ArtDeliverable(
            req_id="ART-001",
            title="灯台主体与背景光晕",
            linked_gdd_ref="GDD-M01",
            reuse_group=reuse_group,
            deliverable_spec="灯台多态主体与背景/光晕 overlay。",
        )

    def _f1_payload(self, *, sprites_reuse_group=None):
        lamp_base = "art-scn-001-lamp-base"
        off_svg = synthesize_svg_bytes(
            asset_id="LAMP_OFF", width=128, height=128, palette=PALETTE, state="off"
        ).decode()
        on_svg = synthesize_svg_bytes(
            asset_id="LAMP_ON", width=128, height=128, palette=PALETTE, state="on"
        ).decode()
        bg_svg = _svg(
            1280,
            720,
            f'<rect x="0" y="0" width="1280" height="720" fill="{PALETTE[0]}"/>'
            f'<circle cx="640" cy="360" r="48" fill="{PALETTE[2]}"/>',
            "bg",
        )
        glow_svg = _svg(
            1280,
            720,
            f'<polygon points="640,300 700,360 640,420 580,360" fill="{PALETTE[1]}"/>',
            "glow",
        )
        items = [
            {
                "asset_id": "SCN-BG",
                "req_id": "ART-001",
                "file": "game/assets/art/art-001/scn_bg.svg",
                "kind": "overlay",
                "size_px": [1280, 720],
                "base_frame_id": "art-scn-001-bg/glow",
                "state": "off",
            },
            {
                "asset_id": "SCN-GLOW",
                "req_id": "ART-001",
                "file": "game/assets/art/art-001/scn_glow.svg",
                "kind": "overlay",
                "size_px": [1280, 720],
                "base_frame_id": "art-scn-001-glow",
                "state": "off",
            },
            {
                "asset_id": "LAMP_OFF",
                "req_id": "ART-001",
                "file": "game/assets/art/art-001/lamp_off.svg",
                "kind": "sprite",
                "size_px": [128, 128],
                "base_frame_id": lamp_base,
                "state": "off",
                **(
                    {"reuse_group": sprites_reuse_group}
                    if sprites_reuse_group
                    else {}
                ),
            },
            {
                "asset_id": "LAMP_ON",
                "req_id": "ART-001",
                "file": "game/assets/art/art-001/lamp_on.svg",
                "kind": "sprite",
                "size_px": [128, 128],
                "base_frame_id": lamp_base,
                "state": "on",
                **(
                    {"reuse_group": sprites_reuse_group}
                    if sprites_reuse_group
                    else {}
                ),
            },
        ]
        return items, {
            "scn_bg.svg": bg_svg,
            "scn_glow.svg": glow_svg,
            "lamp_off.svg": off_svg,
            "lamp_on.svg": on_svg,
        }

    def test_f1_overlay_background_does_not_join_sprite_reuse_group_or_state_pairs(self):
        art_item = self._art_deliverable(reuse_group="REG-001-LAMP")
        session, bundle, task = _art_env(art_item)
        items, svgs = self._f1_payload()
        with tempfile.TemporaryDirectory(prefix="w4-art-f1-") as tmp:
            report = _run_art_l1(Path(tmp), session, bundle, task, items, svgs)
        self.assertTrue(report.passed, report.failed_checks)
        checks = {r.check_id: r for r in report.check_records}
        self.assertEqual(checks["ART.REUSE.DECLARED"].result, "PASS")
        self.assertEqual(checks["ART.PALETTE"].result, "PASS")
        self.assertEqual(checks["ART.STATE.STRUCT_DIFF"].result, "PASS")
        pairs = checks["ART.STATE.STRUCT_DIFF"].evidence.get("pairs") or []
        self.assertEqual(len(pairs), 1, pairs)
        self.assertEqual(sorted(pairs[0]["asset_ids"]), ["LAMP_OFF", "LAMP_ON"])

    def test_f1_explicit_entry_reuse_group_is_used_and_inconsistent_base_still_fails(self):
        art_item = self._art_deliverable(reuse_group="REG-001-LAMP")
        session, bundle, task = _art_env(art_item)
        items, svgs = self._f1_payload(sprites_reuse_group="REG-001-LAMP")
        with tempfile.TemporaryDirectory(prefix="w4-art-f1-explicit-") as tmp:
            report = _run_art_l1(Path(tmp), session, bundle, task, items, svgs)
        self.assertTrue(report.passed, report.failed_checks)

        # 同一显式 reuse_group 内 base_frame_id 不一致仍必须被拒。
        items_bad, svgs_bad = self._f1_payload(sprites_reuse_group="REG-001-LAMP")
        for entry in items_bad:
            if entry["asset_id"] in {"LAMP_OFF", "LAMP_ON"}:
                entry["base_frame_id"] = (
                    "art-scn-001-lamp-base" if entry["asset_id"] == "LAMP_OFF"
                    else "art-scn-001-other-base"
                )
        with tempfile.TemporaryDirectory(prefix="w4-art-f1-mismatch-") as tmp:
            report_bad = _run_art_l1(
                Path(tmp), session, bundle, task, items_bad, svgs_bad
            )
        self.assertFalse(report_bad.passed)
        self.assertTrue(
            any("同复用组存在多个不一致的 base_frame_id" in msg
                for msg in report_bad.failed_checks),
            report_bad.failed_checks,
        )

    def test_f1_same_object_broken_silhouette_still_rejected(self):
        art_item = self._art_deliverable(reuse_group="REG-001-LAMP")
        session, bundle, task = _art_env(art_item)
        gray_circle = _svg(
            128,
            128,
            f'<circle cx="64" cy="64" r="38" fill="{PALETTE[0]}" stroke="{PALETTE[3]}" stroke-width="3"/>',
            "off",
        )
        beam_on = synthesize_svg_bytes(
            asset_id="SEARCHLIGHT_ON",
            width=128,
            height=128,
            palette=PALETTE,
            state="beam",
        ).decode()
        items = [
            {
                "asset_id": "LAMP_OFF",
                "req_id": "ART-001",
                "file": "game/assets/art/art-001/lamp_off.svg",
                "kind": "sprite",
                "size_px": [128, 128],
                "base_frame_id": "art-scn-001-lamp-base",
                "state": "off",
            },
            {
                "asset_id": "LAMP_ON",
                "req_id": "ART-001",
                "file": "game/assets/art/art-001/lamp_on.svg",
                "kind": "sprite",
                "size_px": [128, 128],
                "base_frame_id": "art-scn-001-lamp-base",
                "state": "on",
            },
        ]
        with tempfile.TemporaryDirectory(prefix="w4-art-sil-") as tmp:
            report = _run_art_l1(
                Path(tmp),
                session,
                bundle,
                task,
                items,
                {"lamp_off.svg": gray_circle, "lamp_on.svg": beam_on},
            )
        self.assertFalse(report.passed)
        self.assertTrue(
            any("主体轮廓断裂" in msg for msg in report.failed_checks),
            report.failed_checks,
        )

    def test_f8_palette_alias_and_real_palette_violation(self):
        art_item = ArtDeliverable(
            req_id="ART-001",
            title="调色板测试",
            linked_gdd_ref="GDD-M01",
            deliverable_spec="单张矢量测试。",
        )
        session, bundle, task = _art_env(art_item, palette_key="palette")
        ok_svg = _svg(
            64,
            64,
            f'<rect x="0" y="0" width="64" height="64" fill="{PALETTE[0]}"/>'
            f'<circle cx="32" cy="32" r="10" fill="{PALETTE[1]}"/>',
            "ok",
        )
        item = [{
            "asset_id": "A1",
            "req_id": "ART-001",
            "file": "game/assets/art/art-001/a1.svg",
            "kind": "vector",
            "size_px": [64, 64],
        }]
        with tempfile.TemporaryDirectory(prefix="w4-art-palette-ok-") as tmp:
            report_ok = _run_art_l1(
                Path(tmp), session, bundle, task, item, {"a1.svg": ok_svg}
            )
        self.assertTrue(report_ok.passed, report_ok.failed_checks)
        checks = {r.check_id: r for r in report_ok.check_records}
        self.assertEqual(checks["ART.PALETTE"].result, "PASS")

        bad_svg = _svg(
            64,
            64,
            '<rect x="0" y="0" width="64" height="64" fill="#FFFFFF"/>',
            "bad",
        )
        with tempfile.TemporaryDirectory(prefix="w4-art-palette-bad-") as tmp:
            report_bad = _run_art_l1(
                Path(tmp), session, bundle, task, item, {"a1.svg": bad_svg}
            )
        self.assertFalse(report_bad.passed)
        checks_bad = {r.check_id: r for r in report_bad.check_records}
        self.assertEqual(checks_bad["ART.PALETTE"].result, "FAIL")
        self.assertTrue(
            any("色板外颜色" in msg for msg in report_bad.failed_checks),
            report_bad.failed_checks,
        )


class TestQaFinalSummaryL2Error(unittest.TestCase):
    def test_summary_preserves_l2_error(self):
        err = {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "timeout"}
        report = QaFinalReport(
            project_id="p",
            spec_version="v1.0.0",
            l2_error=err,
        )
        self.assertEqual(report.summary().get("l2_error"), err)
        report_from_dict = QaFinalReport.model_validate({
            "project_id": "p",
            "spec_version": "v1.0.0",
            "l2_error": "QA 超时",
        })
        self.assertEqual(report_from_dict.summary().get("l2_error"), "QA 超时")
        no_error = QaFinalReport(project_id="p", spec_version="v1.0.0")
        self.assertIn("l2_error", no_error.summary())
        self.assertIsNone(no_error.summary()["l2_error"])


class TestMixedCaseContractSymbols(unittest.TestCase):
    MIXED = ("ST_Mode", "IN_PrimaryFire", "EVT_ShotFired", "EVT_BoltHit", "EVT_WaveStarted")

    def test_mixed_case_identifiers_and_internal_lowercase_separation(self):
        for token in self.MIXED:
            self.assertTrue(is_contract_identifier(token), token)
            self.assertEqual(classify_contract_symbol(token, set()), "unknown-contract-id", token)
            self.assertEqual(
                classify_contract_symbol(token, {token}), "allowed-contract-id", token
            )
        for internal in ("ST_lowercase", "EVT_lowercase", "IN_lowercase",
                         "st_lowercase", "In_NotContract", "submittedEvidence",
                         "currentDay", "final_state"):
            self.assertFalse(is_contract_identifier(internal), internal)
            self.assertEqual(classify_contract_symbol(internal, set()), "internal-key", internal)
        # allowed 列表优先判定（即便 ID 以非规范小写开头，只要精确在白名单内）。
        self.assertEqual(
            classify_contract_symbol("ST_lowercase", {"ST_lowercase"}),
            "allowed-contract-id",
        )

    def test_mixed_case_extraction_with_ascii_boundaries(self):
        text = (
            "开局ST_Mode=1，输入IN_PrimaryFire；事件EVT_ShotFired/EVT_BoltHit/"
            "EVT_WaveStarted，而 ST_lowercase 与 submittedEvidence 不是契约ID。"
        )
        found = find_contract_identifiers(text)
        for token in self.MIXED:
            self.assertIn(token, found)
        self.assertNotIn("ST_lowercase", found)
        self.assertNotIn("ST_M", found)
        self.assertEqual(find_unknown_contract_ids(text, set(self.MIXED)), [])
        self.assertEqual(
            find_unknown_contract_ids(text, {"ST_Mode"}),
            sorted(
                [t for t in self.MIXED if t != "ST_Mode"],
                key=found.index,
            ),
        )

    def test_contracts_builder_and_validator_accept_mixed_case(self):
        self.assertEqual(extract_explicit_input_id("IN_PrimaryFire：按下开火"), "IN_PrimaryFire")
        self.assertEqual(extract_explicit_input_id("IN_IN_PrimaryFire (容错)"), "IN_PrimaryFire")
        self.assertIsNone(extract_explicit_input_id("IN_lowercase：非法"))
        self.assertEqual(
            STATE_OR_EVENT_RE.findall("使用ST_Mode与EVT_ShotFired，排除ST_lowercase"),
            ["ST_Mode", "EVT_ShotFired"],
        )
        sys_req = SystemRequirements(
            schema_version="system_requirements/v1.1",
            discipline="system",
            milestone_scope="MVP",
            global_constraints={},
            stage_deliverables=[
                SystemDeliverable(
                    req_id="SYS-001",
                    title="开关灯混合大小写契约",
                    linked_gdd_ref="GDD-M01",
                    inputs=["IN_PrimaryFire", "IN_SecondaryFire：副开火"],
                    business_rules=[
                        "点击 ST_Mode 触发 EVT_ShotFired 与 EVT_BoltHit，"
                        "EVT_WaveStarted 到达时保持 ST_Mode；ST_lowercase 不是契约ID。"
                    ],
                    exposed_state_ids=[
                        StateDef(id="ST_Mode", value_type="int", meaning="模式")
                    ],
                    emitted_event_ids=[
                        EventDef(id="EVT_ShotFired", meaning="开火"),
                        EventDef(id="EVT_BoltHit", meaning="命中"),
                        EventDef(id="EVT_WaveStarted", meaning="波次开始"),
                    ],
                    acceptance_criteria=["ST_Mode 与 EVT_ShotFired 正常工作。"],
                )
            ],
        )
        bundle = SimpleNamespace(
            system_requirements=sys_req,
            narrative_requirements=SimpleNamespace(stage_deliverables=[]),
            art_requirements=SimpleNamespace(stage_deliverables=[]),
            audio_requirements=SimpleNamespace(stage_deliverables=[]),
            manifest=SimpleNamespace(files=[]),
        )
        contract, _changed = build_state_events_contract(bundle)
        self.assertEqual([s.id for s in contract.states], ["ST_Mode"])
        self.assertEqual(
            [e.id for e in contract.events],
            ["EVT_ShotFired", "EVT_BoltHit", "EVT_WaveStarted"],
        )
        self.assertEqual(
            [i.id for i in contract.inputs],
            ["IN_PrimaryFire", "IN_SecondaryFire"],
        )
        self.assertIn("SYS-001", contract.states[0].referenced_by)
        for event in contract.events:
            self.assertIn("SYS-001", event.referenced_by)

    def test_contract_validator_waiver_accepts_mixed_case_rejects_lowercase(self):
        def _waiver_bundle(tmp: Path, linked_states, trigger_events):
            sig = ApprovalSignature(
                status="APPROVED",
                approved_by="director",
                approved_at="2026-12-30T00:00:00Z",
                note="[WAIVE_STEP4_SYMBOLS]",
            )
            manifest = Manifest(
                contract_version="layer1-handoff/v1.2",
                project_id="w4-waiver",
                project_name="w4",
                spec_version="v1.0.0",
                canonical_sha256="a" * 64,
                scope_tier="micro_2d",
                lead_pillars=["gameplay"],
                derived_pillars=[],
                approval_signature=sig,
                interceptors_passed=InterceptorsPassed(
                    linked_gdd_ref_integrity=True,
                    system_no_how_blacklist_clean=True,
                    cross_table_state_event_closed=False,
                    feasibility_cold_reader_audit=True,
                ),
                files=[],
            )
            art_item = SimpleNamespace(
                linked_state_ids=list(linked_states),
                trigger_event_ids=list(trigger_events),
            )
            return SimpleNamespace(
                source_dir=str(tmp),
                manifest=manifest,
                system_requirements=SimpleNamespace(stage_deliverables=[]),
                narrative_requirements=SimpleNamespace(stage_deliverables=[]),
                art_requirements=SimpleNamespace(stage_deliverables=[art_item]),
                audio_requirements=SimpleNamespace(stage_deliverables=[]),
            )

        with tempfile.TemporaryDirectory(prefix="w4-waiver-") as tmp_s:
            tmp = Path(tmp_s)
            bundle = _waiver_bundle(tmp, ["ST_Mode"], ["EVT_ShotFired"])
            waiver_path = tmp / "step4_waivers.json"
            expected_symbols = [
                ["UNDECLARED_EVENT_REF", "EVT_ShotFired"],
                ["UNDECLARED_STATE_REF", "ST_Mode"],
            ]
            waiver_path.write_text(
                json.dumps(
                    {
                        "approved_by": "director",
                        "symbols": sorted(expected_symbols),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            bundle.manifest.files.append(
                ManifestFileEntry(
                    path="step4_waivers.json",
                    role="step4_waivers",
                    sha256=compute_file_sha256(waiver_path),
                )
            )
            self.assertEqual(
                verified_symbol_waivers(bundle),
                {
                    ("UNDECLARED_STATE_REF", "ST_Mode"),
                    ("UNDECLARED_EVENT_REF", "EVT_ShotFired"),
                },
            )
            # 小写开头 ST_lowercase 仍不得被签批豁免绕过。
            bundle_lower = _waiver_bundle(tmp, ["ST_lowercase"], [])
            bundle_lower.manifest.files.append(
                ManifestFileEntry(
                    path="step4_waivers.json",
                    role="step4_waivers",
                    sha256=compute_file_sha256(waiver_path),
                )
            )
            self.assertEqual(verified_symbol_waivers(bundle_lower), set())


if __name__ == "__main__":
    unittest.main()

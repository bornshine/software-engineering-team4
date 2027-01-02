"""Item 46 Phase 1A：视觉风格契约单一事实源、跨层上下文、写域/资产清单、
媒体宿主受管绘制与资产合成器色板约束定向回归。"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from se_contracts import tech_scaffold
from se_contracts.context import pack_task_context
from se_contracts.contracts_builder import (
    build_asset_schemas_contract,
    build_state_events_contract,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.integ_runtime_contract import (
    WRITE_SCOPE,
    is_runtime_managed_forbidden,
    runtime_write_scope,
)
from se_contracts.limits import (
    ART_MANIFEST_COMPACT_CHARS,
    HTML5_DRAWN_ASSETS_TELEMETRY_MAX,
    VISUAL_CONTRACT_CONTEXT_CHARS,
)
from se_contracts.schemas import (
    SessionState,
    TaskKind,
    TaskRecord,
    TechProfile,
)
from se_contracts.visual_contract import (
    compile_visual_style_contract,
    render_godot_theme_tokens_gd,
    render_theme_tokens_css,
    validate_and_normalize_palette,
    wcag_contrast_ratio,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
NODE = shutil.which("node.exe") or shutil.which("node") or ""
MEDIA_RUNTIME = ROOT / "se_contracts" / "templates" / "html5_media_runtime.mjs"

PALETTE_KEYS = (
    "page_bg", "stage_bg", "surface_card", "surface_border",
    "ink_primary", "ink_muted", "accent_primary", "accent_secondary",
    "accent_highlight", "accent_danger", "grid_line",
)


def _contract_inputs():
    bundle = load_handoff_bundle(FIXTURE)
    fixture_contract, _ = build_state_events_contract(bundle)
    tech = TaskRecord(
        task_id="TECH-001",
        title="技术定型",
        kind=TaskKind.TECH,
        dev_stage="DEV_STAGE_1",
        role="ROLE_TECH_LEAD",
        writable_paths=["game/"],
        guidance_notes=["先落骨架。"],
    )
    art = TaskRecord(
        task_id="ART-001",
        title="美术需求",
        kind=TaskKind.ART,
        dev_stage="DEV_STAGE_2",
        role="ROLE_ART",
        req_id="ART-001",
        gdd_ref="GDD-M01",
        writable_paths=["game/assets/art/art-001/"],
        guidance_notes=["美术补充指导。"],
    )
    integ = TaskRecord(
        task_id="INTEG-RUNTIME",
        title="运行时联调",
        kind=TaskKind.SYS,
        dev_stage="DEV_STAGE_3",
        role="ROLE_TECH_LEAD",
        req_id=None,
        gdd_ref=None,
        writable_paths=list(runtime_write_scope("html5-web")),
        guidance_notes=["联调指导。"],
    )
    qa_final = TaskRecord(
        task_id="QA-FINAL",
        title="终检",
        kind=TaskKind.QA_FINAL,
        dev_stage="DEV_STAGE_4",
        role="ROLE_QA_INTEG",
        writable_paths=["game/"],
        guidance_notes=["终检指导。"],
    )
    session = SessionState(
        project_id=bundle.manifest.project_id,
        spec_version=bundle.manifest.spec_version,
        canonical_sha256=bundle.manifest.canonical_sha256,
        scope_tier=bundle.manifest.scope_tier,
        handoff_dir=str(FIXTURE),
        tech_profile=TechProfile(engine_plugin_id="html5-web"),
        state_events=fixture_contract,
        asset_schemas=build_asset_schemas_contract(),
        tasks={t.task_id: t for t in (tech, art, integ, qa_final)},
    )
    return session, bundle, {"TECH": tech, "ART": art, "INTEG": integ, "QA": qa_final}


class VisualContractCoreTests(unittest.TestCase):
    def test_wcag_contrast_detects_invisible_dark_on_dark(self) -> None:
        ratio = wcag_contrast_ratio("#1b2a30", "#171f2a")
        self.assertLess(ratio, 1.5)
        self.assertGreaterEqual(ratio, 1.0)
        palette = {key: "#171f2a" for key in PALETTE_KEYS}
        palette.update({
            "ink_primary": "#1b2a30",
            "ink_muted": "#5a6a70",
            "accent_primary": "#2E6F7E",
            "accent_danger": "#B3423A",
            "surface_border": "#333333",
            "grid_line": "#333333",
        })
        result = validate_and_normalize_palette(palette)
        contrasts = [
            v for v in result["violations"]
            if v.get("code") == "contrast_below_baseline"
        ]
        self.assertTrue(
            any(
                v.get("token") == "ink_primary"
                and v.get("pair") == "ink_primary_on_page_bg"
                and v.get("ratio", 9) < 1.5
                for v in contrasts
            ),
            contrasts,
        )
        # 编译期做确定性对比度校准后，前景与背景达到基线。
        self.assertTrue(result["auto_calibrated"])
        self.assertTrue(result["ok"])
        final_ratio = wcag_contrast_ratio(
            result["palette_tokens"]["ink_primary"],
            result["palette_tokens"]["page_bg"],
        )
        self.assertGreaterEqual(final_ratio, 4.5)

    def test_compile_modes_defaults_and_theme_renderers(self) -> None:
        for mode in ("procedural_vector", "raster_sprite", "hybrid"):
            contract = compile_visual_style_contract({"render_mode": mode})
            self.assertEqual(contract["schema_version"], "visual_style_contract/v1")
            self.assertEqual(contract["render_mode"], mode)
            self.assertFalse(contract["compiled_from_defaults"])
            self.assertEqual(set(contract["palette_tokens"]), set(PALETTE_KEYS))
            for value in contract["palette_tokens"].values():
                self.assertRegex(value, r"^#[0-9A-F]{6}$")

        default_contract = compile_visual_style_contract(None)
        self.assertTrue(default_contract["compiled_from_defaults"])
        self.assertEqual(default_contract["render_mode"], "procedural_vector")
        self.assertEqual(default_contract["layout_spec"]["chrome_mode"], "minimal_integrated")
        defaults = default_contract["palette_tokens"]
        # 不得回退旧紫/黄/红违和默认色板。
        for forbidden in ("#2B1B3D", "#E8C547", "#D94E4E"):
            self.assertNotIn(forbidden, defaults.values())
        self.assertEqual(default_contract["contrast_baseline"]["normal_text_min_ratio"], 4.5)

        css = render_theme_tokens_css(default_contract)
        for key in PALETTE_KEYS:
            self.assertIn(f"--se-{key.replace('_', '-')}:", css)
        gd = render_godot_theme_tokens_gd(default_contract)
        self.assertIn("extends RefCounted", gd)
        self.assertIn("STAGE_BG", gd)
        self.assertIn("Color(\"#ECEBE5\")", gd)
        for key in PALETTE_KEYS:
            self.assertIn(f"COLOR_{key.upper()}", gd)


class CrossLayerVisualContextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.session, cls.bundle, cls.tasks = _contract_inputs()

    def test_four_roles_receive_visual_contract_and_summary(self) -> None:
        for name, task in self.tasks.items():
            with self.subTest(role=name):
                ctx = pack_task_context(self.session, self.bundle, task)
                contract = ctx.get("visual_style_contract")
                self.assertIsInstance(contract, dict, name)
                self.assertEqual(contract.get("schema_version"), "visual_style_contract/v1")
                self.assertIn("palette_tokens", contract)
                compact_size = len(
                    json.dumps(contract, ensure_ascii=False, separators=(",", ":"))
                )
                self.assertLess(compact_size, VISUAL_CONTRACT_CONTEXT_CHARS)
                if name in ("INTEG", "QA"):
                    summary = ctx.get("art_global_constraints_summary")
                    self.assertIsInstance(summary, dict, name)
                    self.assertTrue(summary, name)
                    self.assertIn("visual_direction", summary)
        self.assertIn("game/styles.css", WRITE_SCOPE)
        self.assertIn("game/styles.css", runtime_write_scope("web-canvas-ts"))

    def test_runtime_prompt_and_guidance_cover_visual_contract(self) -> None:
        from execution_plane.integ_runtime import produce_rules_for
        from se_contracts.integ_runtime_contract import default_guidance_for

        params = {
            "engine": "html5-web",
            "engine_family": "html",
            "engine_plugin_id": "html5-web",
            "system_req_ids": [],
            "narrative_req_ids": [],
            "art_req_ids": [],
            "audio_req_ids": [],
            "event_ids": [],
            "write_scope": list(WRITE_SCOPE),
            "required_files": [],
        }
        rules = produce_rules_for(params)
        guidance = default_guidance_for("html5-web")
        combined = rules + "\n" + guidance
        for needle in (
            "visual_style_contract",
            "render_mode",
            "game/styles.css",
            "--se-",
            "theme_tokens.css",
            "drawManagedAsset",
            "art_manifest_compact",
            "role/layer/lifecycle",
            "background",
            "原始引擎代号",
        ):
            self.assertIn(needle, combined, needle)
        self.assertIn("game/styles.css", rules)
        self.assertNotIn("game/styles/theme_tokens.css", WRITE_SCOPE)
        self.assertTrue(is_runtime_managed_forbidden("game/styles/theme_tokens.css"))


class L1Step4VisualPaletteAuditTests(unittest.TestCase):
    def test_step4_blocks_invalid_palette_tokens(self) -> None:
        from types import SimpleNamespace as NS

        from deliberation.step4_auditor import run_step4_audit

        class _Auditor:
            def invoke(self, *_args, **_kwargs):
                return NS(ok=True, payload={
                    "issues": [], "auditor_notes": "ok", "golden_sparks": [],
                })

        class _Registry:
            def get(self, _name):
                return _Auditor()

        boundary = NS(
            project_id="proj-visual-audit",
            scope_tier="micro_2d",
            seed_idea="极简 2D 反应小游戏",
            negatives=[],
            zero_player_text=False,
        )
        skeleton = NS(
            systems=[],
            root=NS(
                system_global_constraints={},
                narrative_global_constraints={},
                art_global_constraints={},
            ),
        )
        tables = {
            disc: {"global_constraints": {}, "stage_deliverables": [], "explicit_na_refs": []}
            for disc in ("system", "narrative", "audio")
        }
        tables["art"] = {
            "global_constraints": {
                "palette_tokens": {
                    **{key: "#171F2A" for key in PALETTE_KEYS},
                    "ink_primary": "#1B2A30",
                }
            },
            "stage_deliverables": [],
            "explicit_na_refs": [],
        }
        step3 = NS(
            reduced_gdd_index={"modules": [], "pacing_summary": {}},
            reduced_master_gdd_md="# demo",
            reduced_requirements=tables,
            understanding_echoes={
                disc: NS(
                    summary="对齐",
                    anti_examples=[],
                    model_dump=lambda mode="json": {"summary": "对齐", "anti_examples": []},
                )
                for disc in ("system", "narrative", "art", "audio")
            },
        )
        report = run_step4_audit(
            boundary,
            skeleton,
            step3,
            [],
            [],
            _Registry(),
        )
        self.assertFalse(report.passed)
        self.assertFalse(report.mechanical_checks["art_palette_contrast_ok"])
        codes = {issue.code for issue in report.issues if issue.severity == "BLOCKING"}
        self.assertIn("ART_PALETTE_CONTRAST_TOO_LOW", codes)


class ArtManifestCompactTests(unittest.TestCase):
    def test_31_assets_complete_and_compact_in_reference(self) -> None:
        from execution_plane.integ_runtime import collect_reference

        entries = [
            {
                "asset_id": f"ART-{idx:03d}",
                "file": f"game/assets/art/a{idx:03d}.svg",
                "role": ("background" if idx == 0 else "fx_transient" if idx % 5 == 0 else "prop_sprite"),
                "layer": ("background" if idx == 0 else "motion_vfx" if idx % 5 == 0 else "core_entities"),
                "lifecycle": ("permanent" if idx == 0 else "event_transient" if idx % 5 == 0 else "state_bound"),
                "size_px": [96 + idx, 96 + idx],
                "binds": {"state_id": "ST_PHASE", "value": idx % 3},
                "when": {"event_trigger": {"event_id": f"EVT_E{idx % 4}"}},
            }
            for idx in range(31)
        ]
        with tempfile.TemporaryDirectory(prefix="item46-art-manifest-") as tmp:
            repo = Path(tmp)
            art_json = repo / "game" / "src" / "generated" / "art_index.json"
            art_json.parent.mkdir(parents=True, exist_ok=True)
            art_json.write_text(
                json.dumps({"items": entries}, ensure_ascii=False), encoding="utf-8"
            )
            art_yaml = repo / "game" / "src" / "generated" / "art_index.yaml"
            art_yaml.write_text(
                yaml.safe_dump({"items": entries[:2]}, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            ref = collect_reference(repo, "head1234", engine="html5-web")
            by_path = {entry["path"]: entry for entry in ref["files"]}
            for rel, expected_ids in (
                ("game/src/generated/art_index.json", [f"ART-{i:03d}" for i in range(31)]),
                ("game/src/generated/art_index.yaml", ["ART-000", "ART-001"]),
            ):
                self.assertIn(rel, by_path)
                excerpt = by_path[rel]["text_excerpt"]
                self.assertIn("art_manifest_compact", excerpt)
                self.assertIn("结构摘要", excerpt)
                self.assertLessEqual(len(excerpt), ART_MANIFEST_COMPACT_CHARS)
                self.assertNotIn("…(+", excerpt)
                self.assertNotIn("只读 JSON 摘要已按预算截断", excerpt)
                for needle in ('"id":', '"file":', '"role":', '"layer":', '"lifecycle":',
                               '"size_px":', '"binds_summary":'):
                    self.assertIn(needle, excerpt, (rel, needle))
                for asset_id in expected_ids:
                    self.assertIn(asset_id, excerpt, (rel, asset_id))
            self.assertIn('"layer":"background"', by_path["game/src/generated/art_index.json"]["text_excerpt"])
            self.assertIn('"lifecycle":"event_transient"', by_path["game/src/generated/art_index.json"]["text_excerpt"])


class ThemeScaffoldAndMediaRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.session, cls.bundle, cls.tasks = _contract_inputs()

    def test_scaffold_emits_theme_tokens_and_index_links_it_first(self) -> None:
        ctx = pack_task_context(self.session, self.bundle, self.tasks["TECH"])
        scaffold = tech_scaffold.build_deterministic_web_tech_scaffold(
            self.session, self.bundle, ctx
        )
        by_path = {entry["path"]: entry["content"] for entry in scaffold["files"]}
        self.assertIn("game/styles/theme_tokens.css", by_path)
        theme_css = by_path["game/styles/theme_tokens.css"]
        self.assertIn("--se-page-bg:", theme_css)
        self.assertIn("--se-stage-bg:", theme_css)
        # fixture 的 primary_bg 色值被映射为 page_bg token
        self.assertIn("#F3EDE0", theme_css)
        index_html = by_path["game/index.html"]
        self.assertIn('href="./styles/theme_tokens.css"', index_html)
        self.assertLess(
            index_html.index("./styles/theme_tokens.css"),
            index_html.index("./styles.css"),
        )
        self.assertIn('data-testid="game-state"', index_html)
        self.assertIn('data-game-state="', index_html)
        self.assertIn('data-testid="game-start"', index_html)
        styles = by_path["game/styles.css"]
        self.assertIn("var(--se-page-bg", styles)
        self.assertIn("var(--se-accent-primary", styles)
        self.assertIn("hud-state-minimal", styles)
        self.assertNotIn("#10151c", styles)

    def test_legacy_styles_hash_whitelist_refreshes_and_preserves_custom(self) -> None:
        self.assertIn(
            "7a76142bbe77fe4bb3b10773052b9de7d5ec4fb8e10e630679a307ce58dd6da2",
            tech_scaffold.LEGACY_STYLES_CSS_TEMPLATE_SHA256,
        )
        self.assertIn(
            "c06a2a022f547ae2589d568d88ff72a512b67def60369a30485eabdab2bf5baa",
            tech_scaffold.LEGACY_HTML5_MEDIA_RUNTIME_TEMPLATE_SHA256,
        )
        from se_contracts.level2_qa import _managed_platform_template_hashes

        managed_hashes = _managed_platform_template_hashes()[
            "game/src/platform/html5_media_runtime.mjs"
        ]
        self.assertIn(
            "c06a2a022f547ae2589d568d88ff72a512b67def60369a30485eabdab2bf5baa",
            managed_hashes,
        )
        self.assertIn(
            tech_scaffold.template_text_sha256(
                MEDIA_RUNTIME.read_text(encoding="utf-8")
            ),
            managed_hashes,
        )
        current = tech_scaffold._render_styles_css()
        legacy = current.replace(
            "  width: auto;\n  max-width: 100%;\n  max-height: calc(100vh - 220px);\n",
            "  width: 100%;\n  max-width: 960px;\n",
            1,
        )
        self.assertNotEqual(legacy, current)
        with tempfile.TemporaryDirectory(prefix="item46-styles-refresh-") as tmp:
            workspace = Path(tmp)
            styles = workspace / "game" / "styles.css"
            styles.parent.mkdir(parents=True, exist_ok=True)
            styles.write_text(legacy, encoding="utf-8", newline="\n")
            refreshed = tech_scaffold.refresh_managed_scaffold_files(
                workspace, initial_state="playing"
            )
            self.assertIn("game/styles.css", refreshed)
            self.assertEqual(
                tech_scaffold.normalize_template_text(styles.read_text(encoding="utf-8")),
                tech_scaffold.normalize_template_text(current),
            )
            custom = current + "\n/* ai edited */\n"
            styles.write_text(custom, encoding="utf-8", newline="\n")
            refreshed_again = tech_scaffold.refresh_managed_scaffold_files(
                workspace, initial_state="playing"
            )
            self.assertNotIn("game/styles.css", refreshed_again)
            self.assertEqual(styles.read_text(encoding="utf-8"), custom)

    def test_plugin_inject_harness_derives_theme_tokens_from_contract(self) -> None:
        import importlib.util

        plugin_path = ROOT / "plugins" / "engines" / "html5-web" / "plugin.py"
        spec = importlib.util.spec_from_file_location("_item46_html5_plugin", plugin_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        contract = compile_visual_style_contract({
            "render_mode": "hybrid",
            "palette_tokens": AssetSynthVisualContractTests()._palette(),
        })
        with tempfile.TemporaryDirectory(prefix="item46-plugin-theme-") as tmp:
            ws = Path(tmp)
            modified = module.HTML5WebPlugin().inject_harness(
                self.session, ws, visual_style_contract=contract
            )
            self.assertIn("game/styles/theme_tokens.css", modified)
            theme = (ws / "game" / "styles" / "theme_tokens.css").read_text(encoding="utf-8")
            self.assertIn("#F1EFE6", theme)
            self.assertIn("--se-page-bg:", theme)
            index_html = (ws / "game" / "index.html").read_text(encoding="utf-8")
            self.assertIn("./styles/theme_tokens.css", index_html)
            self.assertIn('data-testid="game-state"', index_html)

    @unittest.skipUnless(NODE, "需要 Node.js 执行 drawManagedAsset 实测")
    def test_media_runtime_draw_managed_asset_aspect_and_telemetry(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import {{ drawManagedAsset }} from {json.dumps(MEDIA_RUNTIME.as_uri())};
const calls = [];
const ctx = {{ drawImage(...args) {{ calls.push(args); }} }};
const img96 = {{ complete: true, naturalWidth: 96, naturalHeight: 96 }};
const win = {{}};
const drawn = drawManagedAsset(
  ctx,
  {{ entry: {{ asset_id: "STAMP", file: "game/assets/art/stamp.svg", role: "fx_transient", lifecycle: "event_transient" }}, image: img96 }},
  {{ x: 0, y: 0, w: 960, h: 540 }},
  {{ win }},
);
assert.equal(drawn.drawnW, 540);
assert.equal(drawn.drawnH, 540);
assert.equal(drawn.aspectDistortion, 1);
assert.equal(drawn.layer, "motion_vfx");
assert.equal(drawn.lifecycle, "event_transient");
const tel = win.__SE_RUNTIME_TELEMETRY__;
assert.ok(Array.isArray(tel.drawnAssets));
assert.equal(tel.drawnAssets.length, 1);
assert.equal(tel.drawnAssets[0].id, "STAMP");
assert.equal(tel.drawnAssets[0].drawnW, 540);
assert.equal(tel.drawnAssets[0].naturalW, 96);
const r2 = drawManagedAsset(
  ctx,
  {{ entry: {{ asset_id: "STAMP2", file: "game/assets/art/stamp2.svg", role: "fx_transient", layer: "motion_vfx" }}, image: img96 }},
  {{ x: 0, y: 0, w: 960, h: 540 }},
  {{ win, fit: "cover" }},
);
assert.equal(r2.fit, "contain");
assert.equal(r2.drawnW, 540);
const imgBg = {{ complete: true, naturalWidth: 1280, naturalHeight: 720 }};
const bg = drawManagedAsset(
  ctx,
  {{ entry: {{ asset_id: "BG", file: "game/assets/art/bg.svg", role: "background", layer: "background", lifecycle: "permanent" }}, image: imgBg }},
  {{ x: 0, y: 0, w: 960, h: 540 }},
  {{ win, fit: "cover" }},
);
assert.equal(bg.fit, "cover");
assert.equal(bg.drawnW, 960);
assert.equal(bg.drawnH, 540);
assert.equal(bg.layer, "background");
assert.equal(calls[calls.length - 1].length, 9);
for (let i = 0; i < {HTML5_DRAWN_ASSETS_TELEMETRY_MAX + 20}; i++) {{
  const rec = drawManagedAsset(
    ctx,
    {{ entry: {{ asset_id: `A${{i}}`, file: `game/assets/art/a${{i}}.svg`, role: "prop_sprite" }}, image: img96 }},
    {{ x: 0, y: 0, w: 128, h: 128 }},
    {{ win }},
  );
  assert.ok(rec);
}}
assert.equal(
  win.__SE_RUNTIME_TELEMETRY__.drawnAssets.length,
  {HTML5_DRAWN_ASSETS_TELEMETRY_MAX},
);
console.log(JSON.stringify({{ calls: calls.length }}));
"""
        with tempfile.TemporaryDirectory(prefix="item46-media-node-") as tmp:
            script_path = Path(tmp) / "check.mjs"
            script_path.write_text(script, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(script_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class AssetSynthVisualContractTests(unittest.TestCase):
    def _palette(self):
        return {
            "page_bg": "#F1EFE6",
            "stage_bg": "#E7E4D9",
            "surface_card": "#DDD9CC",
            "surface_border": "#A9A696",
            "ink_primary": "#1C2A2E",
            "ink_muted": "#4B5C60",
            "accent_primary": "#276B73",
            "accent_secondary": "#437A66",
            "accent_highlight": "#3F9EAA",
            "accent_danger": "#A8463C",
            "grid_line": "#C9C5B8",
        }

    def test_materialize_art_binds_contract_palette_and_clean_unknown_state(self) -> None:
        from execution_plane.asset_synth import materialize_assets
        from se_contracts.schemas import ArtifactFile, ArtifactManifest

        contract = compile_visual_style_contract({
            "render_mode": "procedural_vector",
            "palette_tokens": self._palette(),
        })
        allowed = {value.upper() for value in contract["palette_tokens"].values()}
        with tempfile.TemporaryDirectory(prefix="item46-asset-synth-") as tmp:
            root = Path(tmp)
            scope = "game/assets/art/art-001/"
            art_dir = root / scope
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "index.yaml").write_text(
                yaml.safe_dump({
                    "items": [
                        {"asset_id": "FX_FROZEN", "file": "fx_frozen.svg", "kind": "fx",
                         "size_px": [128, 128], "state": "frozen"},
                        {"asset_id": "FX_MOLTEN", "file": "fx_molten.svg", "kind": "fx",
                         "size_px": [128, 128], "state": "molten"},
                        {"asset_id": "PLAIN", "file": "plain.svg", "kind": "sprite",
                         "size_px": [128, 128]},
                    ]
                }, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            ctx = {
                "kind": "ART",
                "task_id": "ART-001",
                "writable_paths": [scope],
                "requirement": {"req_id": "ART-001"},
                "discipline_global_constraints": {},
                "visual_style_contract": contract,
            }
            manifest = materialize_assets(
                kind="ART",
                ctx=ctx,
                workdir=root,
                manifest=ArtifactManifest(task_id="ART-001", attempt=1, files=[]),
            )
            self.assertTrue(manifest.files)
            frozen = (art_dir / "fx_frozen.svg").read_text(encoding="utf-8")
            molten = (art_dir / "fx_molten.svg").read_text(encoding="utf-8")
            plain = (art_dir / "plain.svg").read_text(encoding="utf-8")
            self.assertEqual(frozen, (art_dir / "fx_frozen.svg").read_text(encoding="utf-8"))
            self.assertNotEqual(frozen, molten)
            import re as _re
            for svg in (frozen, molten, plain):
                colors = {c.upper() for c in _re.findall(r"#[0-9A-Fa-f]{6}", svg)}
                self.assertTrue(colors)
                self.assertTrue(colors <= allowed, (colors - allowed))
                for old_bad in ("#2B1B3D", "#E8C547", "#D94E4E"):
                    self.assertNotIn(old_bad, svg)
            # 未知 state 不再用射线插棍子：无 <line> 放射线，仍在共享主体内给出清晰几何标示。
            self.assertNotIn("<line", frozen)
            self.assertNotIn("<line", molten)
            self.assertIn("<rect", frozen)

            # 无视觉契约的旧单测场景使用中性低饱和色板，而非旧紫/黄/红。
            root2 = Path(tmp) / "legacy"
            scope2 = "game/assets/art/art-002/"
            art_dir2 = root2 / scope2
            art_dir2.mkdir(parents=True, exist_ok=True)
            (art_dir2 / "index.yaml").write_text(
                yaml.safe_dump({"items": [
                    {"asset_id": "LEGACY_ICON", "file": "icon.svg", "kind": "sprite",
                     "size_px": [128, 128]},
                ]}, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            ctx2 = {
                "kind": "ART",
                "task_id": "ART-002",
                "writable_paths": [scope2],
                "requirement": {"req_id": "ART-002"},
                "discipline_global_constraints": {},
            }
            materialize_assets(
                kind="ART",
                ctx=ctx2,
                workdir=root2,
                manifest=ArtifactManifest(task_id="ART-002", attempt=1, files=[]),
            )
            legacy_svg = (art_dir2 / "icon.svg").read_text(encoding="utf-8")
            for old_bad in ("#2B1B3D", "#E8C547", "#D94E4E"):
                self.assertNotIn(old_bad, legacy_svg)


if __name__ == "__main__":
    unittest.main()

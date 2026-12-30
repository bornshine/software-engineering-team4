"""P0-1 M05 量化门：SVG 结构差异预检 + state 枚举合成 + 逐项合成。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from execution_plane.asset_synth import (
    ART_STATES,
    infer_art_state,
    materialize_assets,
    normalize_art_state,
    synthesize_svg_bytes,
)
from orchestrator.engine import OrchestratorEngine
from se_contracts.check_registry import (
    ART_STATE_DIFF_CHECK_ID,
    evaluate_art_state_pairs,
    svg_structural_diff,
)
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.schemas import ArtifactFile, ArtifactManifest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PALETTE = ["#2B1B3D", "#E8C547", "#D94E4E", "#F4EFE6", "#5E8C61"]


def _svg(w: int, h: int, body: str, title: str = "x") -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
            f'viewBox="0 0 {w} {h}"><title>{title}</title>{body}</svg>')


class TestSvgStructuralDiff(unittest.TestCase):
    def test_isomorphic_only_resize_rejected(self):
        a = _svg(128, 128, '<rect x="16" y="16" width="96" height="96" fill="#E8C547"/>'
                           '<circle cx="64" cy="64" r="20" fill="#D94E4E"/>')
        b = _svg(256, 256, '<rect x="32" y="32" width="192" height="192" fill="#E8C547"/>'
                           '<circle cx="128" cy="128" r="40" fill="#D94E4E"/>')
        diff = svg_structural_diff(a, b)
        self.assertEqual(diff["score"], 0.0)
        self.assertFalse(diff["passed"])
        self.assertIn("同构", diff["feedback"])

    def test_isomorphic_only_recolor_and_label_rejected(self):
        a = _svg(128, 128, '<rect x="16" y="16" width="96" height="96" fill="#E8C547"/>', "ON")
        b = _svg(128, 128, '<rect id="off" x="16" y="16" width="96" height="96" fill="#5E8C61" opacity="0.4"/>', "OFF")
        diff = svg_structural_diff(a, b)
        self.assertEqual(diff["score"], 0.0)
        self.assertFalse(diff["passed"])

    def test_true_structural_difference_passes(self):
        a = _svg(128, 128, '<rect x="16" y="16" width="96" height="96" fill="#E8C547"/>'
                           '<circle cx="64" cy="64" r="20" fill="#D94E4E"/>')
        b = _svg(128, 128, '<polygon points="64,8 120,112 8,112" fill="none" stroke="#D94E4E" stroke-dasharray="8 6"/>'
                           '<line x1="16" y1="112" x2="112" y2="16" stroke="#E8C547" stroke-width="4"/>')
        diff = svg_structural_diff(a, b)
        self.assertTrue(diff["passed"], diff)

    def test_unparseable_svg_rejected_with_feedback(self):
        diff = svg_structural_diff("<svg><rect", _svg(64, 64, '<circle cx="32" cy="32" r="10"/>'))
        self.assertFalse(diff["passed"])
        self.assertIn("解析", diff["feedback"])

    def test_evaluate_pairs_grouping_and_skipped(self):
        on = synthesize_svg_bytes(asset_id="A", width=128, height=128, palette=PALETTE, state="on").decode()
        off = synthesize_svg_bytes(asset_id="B", width=128, height=128, palette=PALETTE, state="off").decode()
        result = evaluate_art_state_pairs([
            {"asset_id": "A", "state": "on", "file": "a.svg", "group": "g1", "svg_text": on},
            {"asset_id": "B", "state": "off", "file": "b.svg", "group": "g1", "svg_text": off},
            {"asset_id": "C", "state": "off", "file": "c.svg", "group": "g2", "svg_text": off},
            {"asset_id": "D", "state": "", "file": "d.svg", "group": "g1", "svg_text": off},
        ])
        self.assertTrue(result["applicable"])
        self.assertTrue(result["passed"], result["failures"])
        self.assertEqual(len(result["pairs"]), 1)


class TestStateEnumSynth(unittest.TestCase):
    def test_normalize_and_infer_state(self):
        self.assertEqual(normalize_art_state("ON"), "on")
        self.assertEqual(normalize_art_state("cooldown"), "rewind")
        self.assertEqual(normalize_art_state("frozen"), "frozen")  # 未知 state 走变体
        self.assertIsNone(normalize_art_state(""))
        self.assertEqual(infer_art_state({"state": "warn", "asset_id": "X_ON"}), "warn")
        self.assertEqual(infer_art_state({"asset_id": "LIGHTBEAM_OFF_OUTLINE"}), "off")

    def test_all_canonical_states_pairwise_distinguishable(self):
        svgs = {
            s: synthesize_svg_bytes(asset_id=f"A-{s}", width=256, height=256,
                                    palette=PALETTE, state=s).decode()
            for s in ART_STATES
        }
        for i, a in enumerate(ART_STATES):
            for b in ART_STATES[i + 1:]:
                diff = svg_structural_diff(svgs[a], svgs[b])
                self.assertTrue(diff["passed"], f"{a} vs {b}: {diff}")

    def test_unknown_states_distinguishable_and_deterministic(self):
        a1 = synthesize_svg_bytes(asset_id="X", width=128, height=128, palette=PALETTE, state="frozen")
        a2 = synthesize_svg_bytes(asset_id="X", width=128, height=128, palette=PALETTE, state="frozen")
        b = synthesize_svg_bytes(asset_id="Y", width=128, height=128, palette=PALETTE, state="molten")
        self.assertEqual(a1, a2)
        self.assertTrue(svg_structural_diff(a1.decode(), b.decode())["passed"])


class TestPerItemMaterialize(unittest.TestCase):
    def test_only_missing_or_isomorphic_items_resynthesized(self):
        """模型手写一件合格 SVG 不再全组绕开：缺失项合成、同构项重合成、合格项保留。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scope = "game/assets/art/req-art-001/"
            art_dir = root / scope
            art_dir.mkdir(parents=True)
            good_on = _svg(128, 128,
                           '<rect x="16" y="16" width="96" height="96" fill="#E8C547"/>'
                           '<circle cx="64" cy="64" r="20" fill="#D94E4E"/>'
                           '<polyline points="24,104 64,40 104,104" fill="none" stroke="#F4EFE6" stroke-width="3"/>',
                           "on")
            (art_dir / "on.svg").write_text(good_on, encoding="utf-8")
            # warn 是 on 的等比放大同构件（仅改尺寸），off 缺失
            iso_warn = _svg(256, 256,
                            '<rect x="32" y="32" width="192" height="192" fill="#E8C547"/>'
                            '<circle cx="128" cy="128" r="40" fill="#D94E4E"/>'
                            '<polyline points="48,208 128,80 208,208" fill="none" stroke="#F4EFE6" stroke-width="6"/>',
                            "warn")
            (art_dir / "warn.svg").write_text(iso_warn, encoding="utf-8")
            (art_dir / "notes.txt").write_text("model extra", encoding="utf-8")
            (art_dir / "index.yaml").write_text(yaml.safe_dump({"items": [
                {"asset_id": "DOOR_ON", "file": "on.svg", "kind": "sprite",
                 "size_px": [128, 128], "state": "on"},
                {"asset_id": "DOOR_OFF", "file": "off.svg", "kind": "sprite",
                 "size_px": [128, 128], "state": "off"},
                {"asset_id": "DOOR_WARN", "file": "warn.svg", "kind": "sprite",
                 "size_px": [256, 256], "state": "warn"},
            ]}), encoding="utf-8")
            ctx = {
                "kind": "ART", "task_id": "T-ART",
                "writable_paths": [scope],
                "requirement": {"req_id": "REQ-ART-001", "reuse_group": "door"},
                "discipline_global_constraints": {
                    "color_palette": {f"c{i}": c for i, c in enumerate(PALETTE)}},
            }
            manifest_in = ArtifactManifest(task_id="T-ART", attempt=1, files=[
                ArtifactFile(path=f"{scope}on.svg", sha256=compute_file_sha256(art_dir / "on.svg")),
                ArtifactFile(path=f"{scope}notes.txt", sha256=compute_file_sha256(art_dir / "notes.txt")),
            ])
            manifest = materialize_assets(kind="ART", ctx=ctx, workdir=root, manifest=manifest_in)

            # Batch C (#05): 合格模型件原样保留；缺失 off 已合成；模型手绘同构 warn
            # 不再被静默覆写为跨风格内置模板，保留原件交由 L1 ART.STATE.STRUCT_DIFF 打回修复。
            self.assertEqual((art_dir / "on.svg").read_text(encoding="utf-8"), good_on)
            self.assertTrue((art_dir / "off.svg").is_file())
            warn_now = (art_dir / "warn.svg").read_text(encoding="utf-8")
            self.assertEqual(warn_now, iso_warn)
            self.assertFalse(svg_structural_diff(good_on, warn_now)["passed"])
            # manifest 含三件 + index + 模型其它产物（无条件调用不丢文件）
            paths = {f.path for f in manifest.files}
            self.assertIn(f"{scope}notes.txt", paths)
            self.assertIn(f"{scope}off.svg", paths)
            idx = yaml.safe_load((art_dir / "index.yaml").read_text(encoding="utf-8"))
            self.assertEqual([i["state"] for i in idx["items"]], ["on", "off", "warn"])


class TestLevel1ArtStateGate(unittest.TestCase):
    def _load(self, tmp: str):
        engine = OrchestratorEngine(
            {"state_root": str(Path(tmp) / "st"), "workspace_root": str(Path(tmp) / "ws")},
            base_dir=ROOT, force_mock=True)
        engine.load_project(FIXTURE)
        session = engine.get_session("xiyou-nverguo")
        return session, engine._get_bundle(session)

    def test_level1_rejects_isomorphic_states_and_passes_synthesized(self):
        with tempfile.TemporaryDirectory() as tmp:
            session, bundle = self._load(tmp)
            art_task = next(t for t in session.tasks.values() if t.kind.value == "ART")
            art_item = next(d for d in bundle.art_requirements.stage_deliverables
                            if d.req_id == art_task.req_id)
            palette = [str(v).upper() for v in
                       bundle.art_requirements.global_constraints.get("color_palette", {}).values()] or PALETTE
            scope = f"game/assets/art/{art_task.req_id.lower()}/"
            ws = Path(tmp) / "ws_art"
            (ws / scope).mkdir(parents=True)
            body = (f'<rect x="16" y="16" width="96" height="96" fill="{palette[0]}"/>'
                    f'<circle cx="64" cy="64" r="20" fill="{palette[-1]}"/>')
            (ws / scope / "on.svg").write_text(_svg(128, 128, body, "on"), encoding="utf-8")
            body2 = (f'<rect x="32" y="32" width="192" height="192" fill="{palette[0]}"/>'
                     f'<circle cx="128" cy="128" r="40" fill="{palette[-1]}"/>')
            (ws / scope / "off.svg").write_text(_svg(256, 256, body2, "off"), encoding="utf-8")
            items = [
                {"asset_id": "X_ON", "req_id": art_task.req_id, "file": f"{scope}on.svg",
                 "kind": "sprite", "size_px": [128, 128], "state": "on",
                 "base_frame_id": "BASE"},
                {"asset_id": "X_OFF", "req_id": art_task.req_id, "file": f"{scope}off.svg",
                 "kind": "sprite", "size_px": [256, 256], "state": "off",
                 "base_frame_id": "BASE"},
            ]
            (ws / scope / "index.yaml").write_text(
                yaml.safe_dump({"items": items}), encoding="utf-8")
            files = [ArtifactFile(path=f"{scope}{n}", sha256=compute_file_sha256(ws / scope / n))
                     for n in ("index.yaml", "on.svg", "off.svg")]
            manifest = ArtifactManifest(task_id=art_task.task_id, attempt=1, files=files)
            rep = run_level1_checks(session, bundle, art_task, manifest, ws,
                                    [f.path for f in files], is_mock_mode=False)
            rec = next(r for r in rep.check_records if r.check_id == ART_STATE_DIFF_CHECK_ID)
            self.assertEqual(rec.result, "FAIL")
            self.assertFalse(rep.passed)
            self.assertEqual(rec.evidence["failures"][0]["score"], 0.0)

            # Batch C (#05): 模型手绘同构对不再被静默单件覆写，L1 仍打回触发 R-03 修复；
            # 当缺失由平台从头合成同主体轮廓两态模板时，同一任务顺利过门。
            ctx = {"kind": "ART", "task_id": art_task.task_id,
                   "writable_paths": list(art_task.writable_paths),
                   "requirement": art_item.model_dump(mode="json"),
                   "discipline_global_constraints": bundle.art_requirements.global_constraints}
            preserved = materialize_assets(kind="ART", ctx=ctx, workdir=ws, manifest=manifest)
            rep_still_rejected = run_level1_checks(
                session, bundle, art_task, preserved, ws,
                [f.path for f in preserved.files], is_mock_mode=False,
            )
            rec_still = next(r for r in rep_still_rejected.check_records if r.check_id == ART_STATE_DIFF_CHECK_ID)
            self.assertEqual(rec_still.result, "FAIL")

            # 移除手绘同构件，验证缺失项由平台模板合成（共享中心主体轮廓）可通过 L1 门禁
            (ws / scope / "on.svg").unlink()
            (ws / scope / "off.svg").unlink()
            idx_only = ArtifactManifest(
                task_id=art_task.task_id,
                attempt=2,
                files=[ArtifactFile(path=f"{scope}index.yaml", sha256=compute_file_sha256(ws / scope / "index.yaml"))],
            )
            fixed = materialize_assets(kind="ART", ctx=ctx, workdir=ws, manifest=idx_only)
            rep2 = run_level1_checks(session, bundle, art_task, fixed, ws,
                                     [f.path for f in fixed.files], is_mock_mode=False)
            rec2 = next(r for r in rep2.check_records if r.check_id == ART_STATE_DIFF_CHECK_ID)
            self.assertEqual(rec2.result, "PASS", rec2.evidence)
            self.assertTrue(rep2.passed, rep2.failed_checks)


if __name__ == "__main__":
    unittest.main()

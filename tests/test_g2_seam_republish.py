# -*- coding: utf-8 -*-
"""T5 接缝治理发布保留与真实 build/smoke runner 注入（单元/夹具证据，非真实 API）。

- G2 ``approve_scenarios`` 重发布保留 seam_contract / seam_checkpoints /
  trusted_seam_runner_digests；随后 TotalMerger 产出非空 total_seam_receipts；
- ``StandaloneExecutionRuntime._build_total_merger`` 注入真实
  ``seam_build_smoke_runner``（复用 WorkspaceManager.run_build_and_smoke），
  真正执行 build/smoke 命令而非跳过。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from execution_plane.server import StandaloneExecutionRuntime
from execution_plane.total_merger import TotalMerger
from orchestrator.engine import OrchestratorEngine
from se_contracts.integration import TotalPackageStatus
from se_contracts.schemas import TechProfile
from se_contracts.scenario_runner import author_scenarios_for_sys

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

GOOD_HTML = """<!doctype html>
<html><body>
  <button data-testid="game-start" type="button">开始</button>
  <output data-testid="game-state" data-game-state="playing"></output>
  <script type="module" src="./src/main.js"></script>
</body></html>
"""
GOOD_MAIN_JS = """
const btn = document.querySelector('[data-testid="game-start"]');
const stateEl = document.querySelector('[data-testid="game-state"]');
let progress = 0;
if (btn && stateEl) {
  btn.addEventListener('click', () => {
    progress += 1;
    stateEl.dataset.gameState = progress >= 1 ? 'won' : 'playing';
  });
}
"""
ASSET_DISCIPLINES = ("narrative", "art", "audio")


def _git(repo: Path, *args: str) -> str:
    import subprocess
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, check=True)
    return proc.stdout.strip()


def _commit_files(repo: Path, files: dict, msg: str) -> tuple[str, str]:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")


def _seed_files() -> dict:
    files = {
        "game/index.html": GOOD_HTML,
        "game/src/main.js": GOOD_MAIN_JS,
        "game/contracts/readme.txt": "seed\n",
    }
    for disc in ASSET_DISCIPLINES:
        files[f"game/assets/{disc}/index.json"] = json.dumps(
            {"items": [{"path": "item.txt"}]}, ensure_ascii=False)
        files[f"game/assets/{disc}/item.txt"] = f"{disc} asset body\n"
    return files


class TestG2SeamRepublish(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="g2_seam_republish_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.engine = OrchestratorEngine(
            {
                "state_root": str(self.root / "state"),
                "workspace_root": str(self.root / "ws"),
                "acceptance_governance": {
                    "new_project_basis_version": "acceptance-basis/v3",
                },
                "test_mode": {"all_workers_mock": True,
                              "allow_mock_verification_for_tests": True},
                "policy": {"max_attempts": 3, "human_spot_check": []},
                "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000,
                           "per_attempt_call_cap": 40},
            },
            base_dir=ROOT, force_mock=True, integration_owner="execution",
        )
        self.session, _mode = self.engine.load_project(FIXTURE, engine_plugin_id="html5-web")
        self.bundle = self.engine._get_bundle(self.session)
        self.engine.apply_gate_decision(
            PROJECT, "G1",
            {"action": "confirm",
             "tech_profile": self.session.tech_profile.model_dump(mode="json")})

    def test_g2_republish_preserves_seam_and_total_merger_runs_real_checks(self) -> None:
        state = self.engine._load_e1_e8_state(self.engine.get_session(PROJECT))
        published1 = state["plan"]["published_plan"]
        basis1 = published1["acceptance"]["acceptance_basis"]
        self.assertTrue(basis1.get("seam_contract", {}).get("seam_clauses"))
        self.assertTrue(basis1.get("seam_checkpoints"))
        self.assertTrue(basis1.get("trusted_seam_runner_digests"))
        self.assertTrue(published1.get("seam_checkpoints"))

        def author_locally(*args, **kwargs):
            kwargs["is_mock_mode"] = True
            return author_scenarios_for_sys(*args, **kwargs)

        with (
            patch.object(self.engine, "is_mock_mode", return_value=False),
            patch("orchestrator.engine.author_scenarios_for_sys", side_effect=author_locally),
        ):
            proposal = self.engine.dispatch_ready_groups(PROJECT)
            self.assertTrue(proposal.get("scenario_approval_required"), proposal)
            self.assertTrue(proposal.get("scenario_files"))
            self.engine.apply_gate_decision(PROJECT, "G2", {
                "action": "approve_scenarios",
                "manifest_sha256": proposal["manifest_sha256"],
            })

        state2 = self.engine._load_e1_e8_state(self.engine.get_session(PROJECT))
        published2 = state2["plan"]["published_plan"]
        self.assertEqual(published2["plan_version"], 2)
        basis2 = published2["acceptance"]["acceptance_basis"]
        self.assertEqual(basis2.get("seam_contract"), basis1.get("seam_contract"))
        self.assertEqual(basis2.get("seam_checkpoints"), basis1.get("seam_checkpoints"))
        self.assertEqual(basis2.get("trusted_seam_runner_digests"),
                         basis1.get("trusted_seam_runner_digests"))
        self.assertTrue(published2.get("seam_checkpoints"))

        # L3 TotalMerger：按 G2 重发布后的计划驱动真实接缝检查产出回执。
        merger_root = self.root / "merger_state"
        smoke_calls: list[Path] = []

        def stub_smoke(wd: Path):
            smoke_calls.append(Path(wd))
            return {"result": "PASS", "run_mode": "REAL"}

        merger = TotalMerger(
            merger_root,
            release_plan_provider=lambda _p, _s: {
                "groups": published2["groups"],
                "task_edges": published2.get("task_edges", {}),
                "published_plan": published2,
            },
            require_published_plan=True,
            seam_build_smoke_runner=stub_smoke,
        )
        session = self.engine.get_session(PROJECT)
        row = merger._ensure_integration(PROJECT, SPEC, session=session, bundle=self.bundle)
        repo = Path(row["repo_path"])
        commit, tree = _commit_files(repo, _seed_files(), "seed good merged tree")
        merger.store.update_integration(PROJECT, SPEC, head_commit=commit, head_tree=tree)
        trigger_groups = sorted({
            str(g) for cp in published2.get("seam_checkpoints") or []
            for g in (cp.get("trigger_groups") or [])
        })
        self.assertTrue(trigger_groups)
        from se_contracts.hashing import stable_json_sha256

        for gid in trigger_groups:
            merger.store.insert_package({
                "project_id": PROJECT,
                "spec_version": SPEC,
                "group_id": gid,
                "package_sha256": stable_json_sha256({"gid": gid, "commit": commit}),
                "status": TotalPackageStatus.MERGED.value,
                "candidate_commit": commit,
                "candidate_tree": tree,
                "payload": {
                    "session": session.model_dump(mode="json"),
                    "bundle": self.bundle.model_dump(mode="json"),
                    "group_entry": published2["groups"].get(gid, {"group_id": gid}),
                },
            })
        receipts = merger.run_pending_seams(
            PROJECT, SPEC, session=session, bundle=self.bundle)
        self.assertTrue(receipts, "TotalMerger 必须产出非空 total_seam_receipts")
        self.assertTrue(all(r.get("status") for r in receipts))
        self.assertTrue(smoke_calls, "SEAM.BUILD_AND_ENTRY_STATIC 必须实际调用 build_smoke_runner")
        # 回执应持久化在独立台账，且至少有一条检查记录被真实执行。
        stored = merger.store.list_seam_receipts(PROJECT, SPEC)
        self.assertEqual(len(stored), len(receipts))
        self.assertTrue(any(r.get("status") == "PASS" for r in receipts),
                        [r.get("status") for r in receipts])


class TestServerSeamRunnerInjection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="server_seam_runner_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.rt = StandaloneExecutionRuntime(
            {"state_root": str(self.root / "exec")}, base_dir=ROOT, force_mock=True)
        self.addCleanup(self.rt.close)

    def _checkout(self, name: str, build_ok: bool = True) -> Path:
        total_root = self.rt.state_root / "total_integration"
        checkout = total_root / PROJECT / SPEC / "verify" / name
        (checkout / "contracts").mkdir(parents=True, exist_ok=True)
        profile = TechProfile(
            engine_plugin_id="html5-web",
            runtime_harness={
                "build": "node -e \"process.exit(0)\"",
                "smoke": "node -e \"process.exit(0)\"" if build_ok
                         else "node -e \"process.exit(3)\"",
                "scenario_replay": "node tools/scenario_replay.mjs {scenario_file}",
            },
        )
        (checkout / "contracts" / "tech_profile.yaml").write_text(
            yaml.safe_dump(profile.model_dump(mode="json"), allow_unicode=True),
            encoding="utf-8")
        return checkout

    def test_build_total_merger_injects_real_runner(self) -> None:
        merger = self.rt.service._total_merger
        self.assertIsNotNone(merger)
        self.assertEqual(getattr(merger.seam_build_smoke_runner, "__self__", None), self.rt)

    def test_real_runner_executes_build_and_smoke_commands(self) -> None:
        ok = self.rt._seam_build_smoke_runner(self._checkout("ok"))
        self.assertEqual(ok["result"], "PASS", ok)
        self.assertEqual(ok["run_mode"], "REAL", ok)
        self.assertTrue(ok.get("log_path"))

        bad = self.rt._seam_build_smoke_runner(self._checkout("bad", build_ok=False))
        self.assertEqual(bad["result"], "FAIL", bad)
        self.assertEqual(bad["run_mode"], "REAL", bad)

        missing = self.rt._seam_build_smoke_runner(self._checkout("missing") / "nowhere")
        self.assertEqual(missing["result"], "FAIL")
        self.assertEqual(missing["run_mode"], "NONE")


if __name__ == "__main__":
    unittest.main()

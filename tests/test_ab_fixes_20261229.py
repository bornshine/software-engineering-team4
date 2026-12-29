"""Regression tests for the 2026-12-29 A+B fix batch."""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deliberation.engine import DeliberationEngine
from deliberation.schemas import PillarIdeationState, Step0Boundary, Step0FormInput
from engine_plugins.builtin.web_canvas_ts.plugin import WebCanvasTsPlugin
import execution_app
from execution_plane import ai as exec_ai
from execution_plane import escalation, html_release_entry, playwindow, release_evidence, rework
from execution_plane._merger_qa_final import _TotalMergerQaFinalMixin
from execution_plane._merger_verify import _TotalMergerVerifyMixin
from execution_plane.total_merger import TotalMerger, synthesize_default_release_contract
from orchestrator.execution_channel import SpoolExecutionChannel
from se_contracts.integration import ERR_TOTAL_QA_FINAL_NOT_PASSED, IntegrationError
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.schemas import OrchestratorError
from se_contracts.seam_runner import run_seam_asset_index_binding


def _load_godot_plugin_class():
    plugin_path = ROOT / "plugins" / "engines" / "godot4-2d" / "plugin.py"
    spec = importlib.util.spec_from_file_location("godot4_2d_plugin_ab_test", plugin_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Godot4Plugin


class SpoolSpecUpgradeTest(unittest.TestCase):
    def _make_channel(self, tmpdir: Path, *, allow_spec_upgrade: bool | None = None) -> SpoolExecutionChannel:
        cfg = {
            "project_id": "proj-alpha",
            "spec_version": "v1.0.0",
            "channel_id": "ch-alpha",
            "directory": "spool",
            "send_key_env": "TEST_AB_SPOOL_SEND",
            "receive_key_env": "TEST_AB_SPOOL_RECV",
        }
        if allow_spec_upgrade is not None:
            cfg["allow_spec_upgrade"] = allow_spec_upgrade
        with mock.patch.dict(
            os.environ,
            {
                "TEST_AB_SPOOL_SEND": "11" * 32,
                "TEST_AB_SPOOL_RECV": "22" * 32,
            },
        ):
            return SpoolExecutionChannel(cfg, tmpdir)

    def test_allow_spec_upgrade_true_permits_same_project_v110_and_blocks_cross_project(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ch = self._make_channel(Path(td), allow_spec_upgrade=True)
            msg = ch.send_event("proj-alpha", "v1.1.0", "E1_TASK_AUTHORIZED", {"group_id": "G1"})
            self.assertEqual(msg["event"]["project_id"], "proj-alpha")
            self.assertEqual(msg["event"]["spec_version"], "v1.1.0")
            with self.assertRaises(OrchestratorError) as ctx:
                ch.send_event("proj-beta", "v1.1.0", "E1_TASK_AUTHORIZED", {"group_id": "G1"})
            self.assertEqual(ctx.exception.code, "ERR_EXEC_CHANNEL")

    def test_default_false_rejects_v110(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ch = self._make_channel(Path(td))
            self.assertFalse(ch.allow_spec_upgrade)
            with self.assertRaises(OrchestratorError) as ctx:
                ch.send_event("proj-alpha", "v1.1.0", "E1_TASK_AUTHORIZED", {"group_id": "G1"})
            self.assertEqual(ctx.exception.code, "ERR_EXEC_CHANNEL")


class FrontendDispatchAndReadinessTest(unittest.TestCase):
    def test_app_js_dispatch_pending_markers_and_readiness_default(self) -> None:
        src = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        for marker in ("DISPATCH_PENDING", "last_dispatch_error", "retryPendingDispatch", "↻ 重发待发组"):
            self.assertIn(marker, src)

        match_start = src.index("function getPrestartReadiness()")
        snippet = src[match_start : src.index("\nfunction ", match_start + 10)]
        script = f"""
const executionOverview = {{}};
const runtimeStatusData = {{}};
const sessionData = {{ project_state: "AWAITING_DISPATCH", tech_profile: {{ engine_plugin_id: "html5-web" }} }};
const isMockMode = false;
const layerMode = {{ overall: "live" }};
{snippet}
console.log(JSON.stringify(getPrestartReadiness()));
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        data = json.loads(proc.stdout.strip())
        self.assertFalse(data["model_configured"])
        self.assertFalse(data["ready"])


class ProjectIdCollisionAndMockIsolationTest(unittest.TestCase):
    def test_create_project_same_chinese_name_does_not_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pool_path = tmp / "pool.json"
            pool_path.write_text('{"models":[]}', encoding="utf-8")
            cfg = {
                "state_root": str(tmp / "state"),
                "memory_root": str(tmp / "memory"),
                "model_pool": {"path": str(pool_path), "auto_discover": False},
            }
            engine = DeliberationEngine(cfg, base_dir=ROOT, force_mock=True)
            form = Step0FormInput(
                project_name="西游女儿国测试",
                seed_idea="一个测试用回合制解谜冒险",
                input_mode="form",
            )

            def _fake_boundary(_form, _registry, emit=None):
                return Step0Boundary(
                    project_id="proj-cjk-dup",
                    project_name=_form.project_name,
                    input_mode="form",
                    seed_idea=_form.seed_idea,
                    scope_tier="indie_stylized_2d",
                    lead_pillars=["gameplay"],
                    derived_pillars=["narrative", "art"],
                    narrative_weight_tier="NARRATIVE_HEAVY",
                )

            def _fake_draw(*_args, **_kwargs):
                return PillarIdeationState(pillar="gameplay", cards=[], destroyed_red_ids=[])

            with (
                mock.patch("deliberation.engine.run_step0_boundary", side_effect=_fake_boundary),
                mock.patch("deliberation.engine.draw_and_screen_pillar_cards", side_effect=_fake_draw),
                mock.patch.object(engine, "_schedule_step1_prefetch", return_value=None),
            ):
                s1 = engine.create_project(form)
                s2 = engine.create_project(form)

            self.assertNotEqual(s1.project_id, s2.project_id)
            self.assertEqual(s1.boundary.project_id, s1.project_id)
            self.assertEqual(s2.boundary.project_id, s2.project_id)
            self.assertTrue(engine.store.session_path(s1.project_id).is_file())
            self.assertTrue(engine.store.session_path(s2.project_id).is_file())

    def test_execution_app_mock_isolates_state_root(self) -> None:
        captured: dict = {}

        class _FakeServer:
            def __init__(self, addr, runtime, frontend_dir):
                self.server_port = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def serve_forever(self):
                return None

        def _fake_runtime(cfg, base_dir=None, force_mock=False):
            captured["state_root"] = cfg.get("state_root")
            captured["force_mock"] = force_mock
            return SimpleNamespace(
                effective_mode=lambda: "mock",
                service=SimpleNamespace(force_mock=True),
                load_handoff=lambda _p: None,
            )

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(sys, "argv", ["execution_app.py", "--mock"]),
            mock.patch.object(execution_app, "own_state_root") as mock_own,
            mock.patch.object(execution_app, "StandaloneExecutionRuntime", side_effect=_fake_runtime),
            mock.patch.object(execution_app, "ExecutionHTTPServer", _FakeServer),
            mock.patch.object(execution_app, "l3_startup_tag", return_value="[MOCK]"),
        ):
            mock_own.return_value.__enter__.return_value = None
            mock_own.return_value.__exit__.return_value = False
            execution_app.main()

        self.assertEqual(captured.get("state_root"), ".execution_plane_mock/")
        self.assertTrue(captured.get("force_mock"))


class OpenAiModelEndpointMismatchTest(unittest.TestCase):
    def test_check_ready_and_call_api_block_domestic_models_on_official_openai(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test-dummy"}):
            for bad_model in ("qwen3.8-max", "glm-5.4"):
                spec = exec_ai.Model(
                    adapter="api",
                    provider="openai",
                    model=bad_model,
                    api_key_env="OPENAI_API_KEY",
                    api_base="",
                )
                with self.assertRaises(OrchestratorError) as ctx:
                    spec.check_ready()
                self.assertEqual(ctx.exception.code, "ERR_EXEC_AI_CONFIG")

                calls = exec_ai.Calls(guard=SimpleNamespace())
                with self.assertRaises(OrchestratorError) as ctx2:
                    calls._call_api(spec, "sys", {}, attempts=1)
                self.assertEqual(ctx2.exception.code, "ERR_EXEC_AI_CONFIG")

            # Allowed: gpt-4.1 on official OpenAI endpoint
            ok_official = exec_ai.Model(
                adapter="api",
                provider="openai",
                model="gpt-4.1",
                api_key_env="OPENAI_API_KEY",
                api_base="",
            )
            ok_official.check_ready()

            # Allowed: domestic model behind a custom api_base
            ok_custom = exec_ai.Model(
                adapter="api",
                provider="openai",
                model="qwen3.8-max",
                api_key_env="OPENAI_API_KEY",
                api_base="https://gateway.example.com/v1",
            )
            ok_custom.check_ready()


class EscalationAndCircuitBreakerTest(unittest.TestCase):
    def test_is_api_model_compatible_filters_unknown_models_on_aggregator(self) -> None:
        self.assertTrue(
            escalation.is_api_model_compatible(
                "magpie",
                "http://127.0.0.1:3425/v1",
                "claude-sonnet-4",
                known_models=["claude-sonnet-4", "qwen3.8-max"],
            )
        )
        self.assertFalse(
            escalation.is_api_model_compatible(
                "magpie",
                "http://127.0.0.1:3425/v1",
                "unknown-super-model",
                known_models=["claude-sonnet-4", "qwen3.8-max"],
            )
        )

    def test_run_prepared_falls_back_to_original_agent_on_escalation_error(self) -> None:
        orig_agent = exec_ai.Model(adapter="mock", provider="mock", model="base-model")
        esc_agent = exec_ai.Model(adapter="mock", provider="mock", model="strong-model")
        reviewer = exec_ai.Model(adapter="mock", provider="mock", model="rev-model")

        class _FakeSlot:
            def release(self):
                pass

        class _FakeWorkers:
            def reserve(self, _project, _roster, _kind, _preferred):
                return orig_agent, _FakeSlot()

            def role(self, _project, _name):
                return object()

        runner = object.__new__(exec_ai.ExecutionAiRunner)
        runner.workers = _FakeWorkers()
        roster = SimpleNamespace(
            escalation={},
            reviewer_for=lambda _kind: reviewer,
        )
        prepared = {
            "roster": roster,
            "item": {"task_id": "SYS-001", "discipline": "system"},
            "group": {"group_id": "G1", "dispatch_ai": {"assignments": {}}},
            "budget": {},
            "input_sha256": "abc",
        }
        seen_models: list[str] = []

        def _produce_fn(_s, _b, _g, _item, _budget, *, agent, **_kw):
            seen_models.append(agent.model)
            if agent.model == "strong-model":
                raise OrchestratorError("ERR_UPSTREAM", "escalated model boom")
            return {"ok": True, "model": agent.model}

        with mock.patch.object(
            exec_ai,
            "resolve_escalation",
            return_value=(esc_agent, {"escalated": True, "escalation_model": "strong-model"}),
        ):
            out = runner.run_prepared(
                _produce_fn,
                SimpleNamespace(project_id="p1"),
                object(),
                "submit",
                prepared,
                exec_ai.Calls(guard=SimpleNamespace()),
            )

        self.assertEqual(seen_models, ["strong-model", "base-model"])
        self.assertTrue(out["model_escalation"]["fallback_to_original"])
        self.assertEqual(out["artifact"]["model"], "base-model")

    def test_circuit_alternate_skips_open_and_calls_falls_back_to_original(self) -> None:
        breaker = exec_ai.ModelCircuitBreaker(threshold=1, cooldown_sec=60.0)
        spec = exec_ai.Model(
            adapter="api",
            provider="magpie",
            model="model-a",
            fallback_model="model-b",
            api_key_env="OPENAI_API_KEY",
            api_base="http://127.0.0.1:3425/v1",
        )
        reviewer = exec_ai.Model(
            adapter="api",
            provider="magpie",
            model="model-c",
            api_key_env="OPENAI_API_KEY",
            api_base="http://127.0.0.1:3425/v1",
        )
        roster = SimpleNamespace(
            producers=[SimpleNamespace(provider="magpie", model="model-a", discipline="system")],
            reviewer_for=lambda _d: reviewer,
        )
        calls = exec_ai.Calls(guard=SimpleNamespace(), circuit_breaker=breaker, roster=roster)
        ctx = {"task_id": "SYS-001"}
        breaker.record_failure(("SYS-001", "magpie", "model-a"), reason="timeout")
        breaker.record_failure(("SYS-001", "magpie", "model-b"), reason="timeout")

        alt = calls._circuit_alternate(spec, breaker=breaker, context=ctx)
        self.assertIsNotNone(alt)
        self.assertEqual(alt.model, "model-c")

        attempted: list[str] = []

        def _fake_call(target_spec, _inst, _ctx):
            attempted.append(target_spec.model)
            if target_spec.model == "model-c":
                raise OrchestratorError("ERR_EXEC_AI_TRANSPORT", "alt failed")
            return {"ok": True}

        with mock.patch.object(calls, "_call_with_configured_fallback", side_effect=_fake_call):
            res = calls.call(spec, "inst", ctx)

        self.assertEqual(res, {"ok": True})
        self.assertEqual(attempted, ["model-c", "model-a"])
        self.assertTrue(
            any(ev["event"] == "circuit_alternate_failed_fallback_original" for ev in calls.circuit_events)
        )


class ConvergenceThresholdTest(unittest.TestCase):
    def test_effective_convergence_threshold_relaxes_until_escalated(self) -> None:
        self.assertEqual(rework.CONVERGENCE_FINGERPRINT_THRESHOLD, 2)
        for disc in ("system", "art"):
            item_un = {"discipline": disc, "versions": [], "model_escalation_events": []}
            self.assertEqual(rework.effective_convergence_threshold(item_un), 3)
            item_esc = {
                "discipline": disc,
                "versions": [{"model_escalation": {"escalated": True}}],
                "model_escalation_events": [],
            }
            self.assertEqual(rework.effective_convergence_threshold(item_esc), 2)


class PlaywindowFilterTest(unittest.TestCase):
    def test_discover_packages_filters_project_and_sorts_desc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for rel, pid in (
                ("release/html5/2026-12-01_proj-a_v1.0.0_aaa", "proj-a"),
                ("release/html5/2026-12-20_proj-a_v1.2.0_bbb", "proj-a"),
                ("release/html5/2026-12-25_proj-b_v2.0.0_ccc", "proj-b"),
            ):
                pdir = root / rel
                (pdir / "game").mkdir(parents=True)
                (pdir / "game" / "index.html").write_text("<title>Game</title>", encoding="utf-8")
                (pdir / "release_manifest.json").write_text(
                    json.dumps({"project_id": pid}), encoding="utf-8"
                )

            pkgs = list(playwindow.discover_packages(root, project_id="proj-a").values())
            self.assertEqual(len(pkgs), 2)
            self.assertEqual(
                [p.version_label for p in pkgs],
                ["2026-12-20_proj-a_v1.2.0_bbb", "2026-12-01_proj-a_v1.0.0_aaa"],
            )
            self.assertTrue(all(p.project_id == "proj-a" for p in pkgs))


class SeamAssetAndHtmlRequestGateTest(unittest.TestCase):
    def test_seam_asset_index_binding_scans_yaml_and_generated_res_uri(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            (wd / "game" / "assets" / "art").mkdir(parents=True)
            (wd / "game" / "src" / "generated").mkdir(parents=True)
            (wd / "game" / "assets" / "art" / "ok.png").write_bytes(b"PNGDATA")
            (wd / "game" / "assets" / "art" / "index.yaml").write_text(
                "assets:\n  - path: ok.png\n  - path: missing_from_yaml.png\n",
                encoding="utf-8",
            )
            (wd / "game" / "src" / "generated" / "audio_index.json").write_text(
                json.dumps({"assets": [{"path": "res://assets/audio/missing_sfx.wav"}]}),
                encoding="utf-8",
            )
            bundle = SimpleNamespace(
                narrative_requirements=None,
                art_requirements=None,
                audio_requirements=None,
            )
            fake_contract = SimpleNamespace(contract_sha256="deadbeef")
            with mock.patch("se_contracts.seam_runner.sys_contract_for_checks", return_value=fake_contract):
                rec = run_seam_asset_index_binding(wd, SimpleNamespace(), bundle, seam_id="XINTEG-STATIC-01")
            self.assertEqual(rec.result, "FAIL")
            missing = rec.evidence.get("missing_refs") or []
            missing_paths = {m.get("path") for m in missing if isinstance(m, dict)}
            self.assertIn("missing_from_yaml.png", missing_paths)
            self.assertIn("res://assets/audio/missing_sfx.wav", missing_paths)

    def test_html_release_entry_checks_non_ignored_failed_requests(self) -> None:
        src = inspect.getsource(html_release_entry.run_html_entry)
        self.assertIn("page.failed_requests", src)
        self.assertIn("_is_ignored_local_url", src)


class PlayabilityAndFontWarningTest(unittest.TestCase):
    def test_run_release_entry_passes_verify_playability_true_and_plugin_method_exists(self) -> None:
        src = inspect.getsource(release_evidence.run_release_entry)
        self.assertIn("verify_playability=True", src)
        self.assertTrue(callable(getattr(WebCanvasTsPlugin, "verify_playable_entry", None)))

        captured: dict = {}

        def _fake_html_entry(_checkout, _cases, *, browser_executable=None, verify_playability=False):
            captured["verify_playability"] = verify_playability
            return [{"case": "C1", "step": "S1", "outcome": "ok"}]

        contract = SimpleNamespace(
            engine="html5-web",
            html_cases=[SimpleNamespace(id="C1", steps=[SimpleNamespace(id="S1", outcome="ok")])],
            browser_executable=None,
        )
        with mock.patch("execution_plane.html_release_entry.run_html_entry", side_effect=_fake_html_entry):
            entry, steps = release_evidence.run_release_entry(Path("."), contract)
        self.assertTrue(captured.get("verify_playability"))
        self.assertEqual(entry, "game/index.html")
        self.assertEqual(len(steps), 1)

    def test_godot_plugin_font_warnings_cjk_vs_ascii(self) -> None:
        Godot4Plugin = _load_godot_plugin_class()
        plugin = Godot4Plugin()

        with tempfile.TemporaryDirectory() as td_cjk, tempfile.TemporaryDirectory() as td_ascii:
            for root, code in (
                (Path(td_cjk), 'extends Node\nvar title = "你好世界"\n'),
                (Path(td_ascii), 'extends Node\nvar title = "Hello World"\n'),
            ):
                game = root / "game"
                (game / "src").mkdir(parents=True)
                (game / "project.godot").write_text(
                    '[application]\nrun/main_scene="res://src/main.tscn"\n',
                    encoding="utf-8",
                )
                (game / "src" / "main.tscn").write_text('[gd_scene format=3]\n[node name="Main" type="Node"]\n', encoding="utf-8")
                (game / "src" / "main.gd").write_text(code, encoding="utf-8")

            with mock.patch.object(plugin, "detect_environment") as mock_env:
                mock_env.return_value = SimpleNamespace(available=False, executable_path=None, version=None)
                res_cjk = plugin.verify_playable_entry(Path(td_cjk))
                res_ascii = plugin.verify_playable_entry(Path(td_ascii))

            self.assertTrue(res_cjk.get("font_warnings"))
            self.assertEqual(res_ascii.get("font_warnings"), [])


class QaFinalOrderContractWorkspaceAndMiscTest(unittest.TestCase):
    def test_run_qa_final_runs_build_smoke_before_release_entry(self) -> None:
        src = inspect.getsource(_TotalMergerQaFinalMixin._run_qa_final_locked)
        idx_bs = src.index("run_build_and_smoke(")
        idx_re = src.index("run_release_entry(")
        self.assertLess(idx_bs, idx_re)

    def test_synthesize_default_release_contract(self) -> None:
        self.assertIsNone(synthesize_default_release_contract("", "v1.0.0", {}))
        self.assertIsNone(synthesize_default_release_contract("p", "v1.0.0", {"groups": {}}))
        self.assertIsNone(
            synthesize_default_release_contract(
                "p", "v1.0.0", {"groups": {"G1": {"required": False}}, "plan_sha256": "abc", "acceptance": {"engine": "html5-web"}}
            )
        )
        plan = {
            "plan_sha256": "deadbeef",
            "acceptance": {"engine": "html5-web"},
            "groups": {
                "G1": {"required": True},
                "G2": {"required": False},
            },
        }
        out = synthesize_default_release_contract("proj-x", "v1.0.0", plan)
        assert out is not None
        self.assertEqual(out["required_groups"], ["G1"])
        self.assertEqual(out["optional_groups"], ["G2"])
        self.assertEqual(out["engine"], "html5-web")
        self.assertEqual(out["plan_sha256"], "deadbeef")

    def test_integration_workspace_prefers_npm_ci_with_lockfile(self) -> None:
        src = inspect.getsource(WorkspaceManager.run_build_and_smoke)
        self.assertIn("package-lock.json", src)
        self.assertIn("npm ci --no-audit --no-fund", src)
        self.assertLess(src.index("npm ci --no-audit --no-fund"), src.index("npm install --no-audit --no-fund"))

    def test_build_final_delivery_raises_on_pack_tree_archive_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "repo"
            (repo_dir / ".git").mkdir(parents=True)
            merger = object.__new__(TotalMerger)
            merger.store = SimpleNamespace(
                get_integration=lambda _p, _v: {"qa_final_report": None, "packages": {}},
                list_packages=lambda _p, _v: [],
            )
            merger.blob_store = object()
            merger._sync_head = lambda _p, _v: ("a" * 40, "b" * 40)
            merger.repo_path = lambda _p, _v: repo_dir

            with mock.patch(
                "execution_plane.total_merger.pack_tree_archive",
                side_effect=RuntimeError("archive boom"),
            ):
                with self.assertRaises(IntegrationError) as ctx:
                    merger._build_final_delivery("proj-x", "v1.0.0")
            self.assertEqual(ctx.exception.code, ERR_TOTAL_QA_FINAL_NOT_PASSED)
            self.assertEqual(ctx.exception.evidence.get("reason"), "tree_archive_pack_failed")

    def test_seam_plan_context_silent_for_legacy_and_warns_for_malformed(self) -> None:
        helper = _TotalMergerVerifyMixin._seam_plan_context
        fake_self = SimpleNamespace(
            _current_plan=lambda _p, _v: {"published_plan": {"acceptance": {"acceptance_basis": {}}}}
        )
        with self.assertLogs("execution_plane.total_merger", level="WARNING") as cm_legacy:
            # Emit a sentinel log so assertLogs doesn't fail when helper stays silent
            import logging
            res_legacy = helper(fake_self, "p", "v1.0.0")
            logging.getLogger("execution_plane.total_merger").warning("SENTINEL")
        self.assertIsNone(res_legacy)
        self.assertEqual(len(cm_legacy.output), 1)
        self.assertIn("SENTINEL", cm_legacy.output[0])

        fake_bad = SimpleNamespace(
            _current_plan=lambda _p, _v: {
                "published_plan": {
                    "seam_checkpoints": "not-a-list",
                    "acceptance": {"acceptance_basis": {}},
                }
            }
        )
        with self.assertLogs("execution_plane.total_merger", level="WARNING") as cm_bad:
            res_bad = helper(fake_bad, "p", "v1.0.0")
        self.assertIsNone(res_bad)
        self.assertTrue(any("malformed" in line for line in cm_bad.output))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from execution_plane.ai import Roster
from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.escalation import default_escalation_policies
from execution_plane.total_merger import TotalMerger
from model_library import (
    EXECUTION_ROUTING_ROLES,
    ModelLibraryStore,
    ModelPoolStore,
)
from orchestrator.engine import OrchestratorEngine
from se_contracts.integration import (
    IntegrationSnapshot,
    PackageCounts,
    TotalIntegrationState,
    TotalPackageStatus,
)
from studio.server import (
    StudioHTTPServer,
    _EXECUTION_LONG_ACTION_SUFFIXES,
    _resolve_execution_proxy_timeout,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_json(
    url: str, *, method: str = "GET", payload: Dict[str, Any] | None = None
) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestUiBridgeAndProjections(unittest.TestCase):
    def test_execution_routing_includes_total_qa_and_respects_independence(self) -> None:
        self.assertTrue(any(r.get("key") == "exec::total_qa" for r in EXECUTION_ROUTING_ROLES))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) ModelPoolStore multi-model pool -> valid 11-role Roster with independent total_qa & preserved escalation
            pool = ModelPoolStore(
                root / "_model_pool.json",
                auto_discover=False,
                allow_cli=False,
                exclude_expensive=False,
                allow_non_magpie=True,
            )
            mock_discovery = {
                "scanned_at": "2026-12-23T00:00:00Z",
                "sources": [],
                "discovered_models": [
                    {
                        "id": "magpie::auto/step-5",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/step-5",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "source_id": "magpie",
                        "source_name": "Magpie",
                    },
                    {
                        "id": "magpie::auto/deepseek-v4.1-flash",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/deepseek-v4.1-flash",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "source_id": "magpie",
                        "source_name": "Magpie",
                    },
                    {
                        "id": "magpie::auto/glm-5.4",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/glm-5.4",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "source_id": "magpie",
                        "source_name": "Magpie",
                    },
                    {
                        "id": "magpie::auto/kimi-k3",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/kimi-k3",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "source_id": "magpie",
                        "source_name": "Magpie",
                    },
                    {
                        "id": "magpie::auto/qwen3.8-max",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/qwen3.8-max",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "source_id": "magpie",
                        "source_name": "Magpie",
                    },
                    {
                        "id": "magpie::auto/minimax-m4",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/minimax-m4",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "source_id": "magpie",
                        "source_name": "Magpie",
                    },
                ],
                "clis": [],
                "magpie": {"running": True, "models": []},
                "env_keys": {},
            }
            pool.refresh_local_models(discovery_override=mock_discovery, save=True)
            esc_policies = {
                k: v.model_dump(mode="json") for k, v in default_escalation_policies().items()
            }
            esc_policies["system"]["enabled"] = False
            existing = {"escalation": esc_policies}
            expanded = pool.expand_execution_roster(existing, mode="api")
            self.assertIn("total_qa", expanded)
            self.assertEqual(expanded.get("escalation"), existing["escalation"])
            validated = Roster.model_validate(expanded)
            self.assertIsNotNone(validated.total_qa)
            self.assertEqual(validated.total_qa.adapter, "api")
            self.assertFalse(validated.escalation["system"].enabled)

            # 2a) strategy="single_model" with multiple enabled pool models -> still picks independent real API total_qa
            pool.update({"strategy": "single_model", "single_model_id": "magpie::auto/glm-5.4"})
            single_strat_expanded = pool.expand_execution_roster(existing, mode="api")
            validated_strat = Roster.model_validate(single_strat_expanded)
            self.assertEqual(validated_strat.total_qa.adapter, "api")
            self.assertNotEqual(validated_strat.total_qa.model, validated_strat.merge.model)
            self.assertEqual(single_strat_expanded.get("escalation"), existing["escalation"])

            # 2b) True 1-model-only pool -> falls back total_qa to mock placeholder so Roster independence check passes
            pool_one = ModelPoolStore(
                root / "_model_pool_one.json",
                auto_discover=False,
                allow_cli=False,
                exclude_expensive=False,
                allow_non_magpie=True,
            )
            pool_one.refresh_local_models(
                discovery_override={
                    "scanned_at": "2026-12-23T00:00:00Z",
                    "sources": [],
                    "discovered_models": [mock_discovery["discovered_models"][2]],
                    "clis": [],
                    "magpie": {"running": True, "models": []},
                    "env_keys": {},
                },
                save=True,
            )
            one_expanded = pool_one.expand_execution_roster(existing, mode="api")
            self.assertIn("total_qa", one_expanded)
            validated_one = Roster.model_validate(one_expanded)
            self.assertEqual(validated_one.total_qa.adapter, "mock")
            self.assertEqual(one_expanded.get("escalation"), existing["escalation"])

            # 3) ModelLibraryStore also emits total_qa & preserves escalation
            lib = ModelLibraryStore(root / "_model_library.json")
            lib.update(
                {
                    "models": [
                        {
                            "id": "m-a",
                            "label": "A",
                            "adapter": "api",
                            "provider": "magpie",
                            "model": "auto/glm-5.4",
                            "api_base": "http://127.0.0.1:3425/v1",
                            "api_key_env": "MAGPIE_API_KEY",
                            "enabled": True,
                        },
                        {
                            "id": "m-b",
                            "label": "B",
                            "adapter": "api",
                            "provider": "magpie",
                            "model": "auto/kimi-k3",
                            "api_base": "http://127.0.0.1:3425/v1",
                            "api_key_env": "MAGPIE_API_KEY",
                            "enabled": True,
                        },
                    ],
                    "slots": {
                        "architect": "m-b",
                        "narrative": "m-a",
                        "gameplay": "m-a",
                        "art": "m-a",
                        "audio": "m-a",
                        "qa": "m-b",
                    },
                }
            )
            lib_roster = lib.expand_execution_roster(existing, mode="api")
            self.assertIn("total_qa", lib_roster)
            self.assertEqual(lib_roster.get("escalation"), existing["escalation"])
            validated_lib = Roster.model_validate(lib_roster)
            self.assertIsNotNone(validated_lib.total_qa)

    def test_studio_server_autorun_jobs_and_proxy_timeouts(self) -> None:
        class _DummySrv:
            execution_proxy_timeout = 120.0
            execution_long_proxy_timeout = 240.0

        for suffix in (
            "/execution/autorun_chain",
            "/execution/run_qa_final",
            "/execution/receive",
            "/execution/activate",
            "/execution/declare_complete",
            "/execution/autorun",
        ):
            self.assertIn(suffix, _EXECUTION_LONG_ACTION_SUFFIXES)
            t = _resolve_execution_proxy_timeout(_DummySrv(), "POST", f"/execution/api/projects/p1{suffix}")
            self.assertEqual(t, 240.0)

        t_get = _resolve_execution_proxy_timeout(_DummySrv(), "GET", "/execution/api/projects/p1/execution")
        self.assertEqual(t_get, 120.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
            d_cfg["state_root"] = str(root / ".deliberation")
            d_cfg["memory_root"] = str(root / ".deliberation" / "memory")
            d_cfg["handoff_root"] = str(root / "handoff")
            d_cfg["orchestrator_state_root"] = str(root / ".orchestrator")
            o_cfg = {
                "handoff_root": str(root / "handoff"),
                "state_root": str(root / ".orchestrator"),
                "workspace_root": str(root / "workspace"),
                "test_mode": {"all_workers_mock": True},
            }
            d_eng = DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)
            o_eng = OrchestratorEngine(o_cfg, base_dir=REPO_ROOT, force_mock=True)
            srv = StudioHTTPServer(
                ("127.0.0.1", 0),
                d_eng,
                o_eng,
                studio_frontend_dir=REPO_ROOT / "studio_frontend",
                deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
                orchestrator_frontend_dir=REPO_ROOT / "frontend",
            )
            try:
                self.assertIsInstance(srv.autorun_jobs, AutorunJobs)
            finally:
                srv.server_close()

    def test_studio_cr_to_deliberation_preserves_v2_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
            d_cfg["state_root"] = str(root / ".deliberation")
            d_cfg["memory_root"] = str(root / ".deliberation" / "memory")
            d_cfg["handoff_root"] = str(root / "handoff")
            d_cfg["orchestrator_state_root"] = str(root / ".orchestrator")
            o_cfg = {
                "handoff_root": str(root / "handoff"),
                "state_root": str(root / ".orchestrator"),
                "workspace_root": str(root / "workspace"),
                "test_mode": {"all_workers_mock": True},
            }
            d_eng = DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)
            o_eng = OrchestratorEngine(o_cfg, base_dir=REPO_ROOT, force_mock=True)
            srv = StudioHTTPServer(
                ("127.0.0.1", 0),
                d_eng,
                o_eng,
                studio_frontend_dir=REPO_ROOT / "studio_frontend",
                deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
                orchestrator_frontend_dir=REPO_ROOT / "frontend",
            )
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                pid = "crv2-bridge-demo"
                code, res = _http_json(
                    f"{base}/deliberation/api/projects",
                    method="POST",
                    payload={
                        "project_id": pid,
                        "project_name": "CR v2 桥接测试",
                        "input_mode": "form",
                        "seed_idea": "用光线开关解开古代机关塔的叙事解谜",
                        "negatives": ["禁3D写实"],
                        "scope_tier": "indie_stylized_2d",
                        "lead_pillars": ["narrative", "gameplay"],
                        "ideation_mode": "diverge",
                    },
                )
                self.assertEqual(code, 200, res)
                for _ in range(2):
                    ps = res["session"]["pillar_states"][res["session"]["active_pillar_index"]]
                    pick = next(c for c in ps["cards"] if not c["destroyed_by_guard"])
                    code, res = _http_json(
                        f"{base}/deliberation/api/projects/{pid}/step1/tray/add",
                        method="POST",
                        payload={"card_id": pick["card_id"]},
                    )
                    self.assertEqual(code, 200, res)
                    code, res = _http_json(
                        f"{base}/deliberation/api/projects/{pid}/step1/tray/commit",
                        method="POST",
                        payload={"card_ids": [pick["card_id"]]},
                    )
                    self.assertEqual(code, 200, res)
                for item in res["session"]["step2"]["pile_a_proposals"]:
                    code, res = _http_json(
                        f"{base}/deliberation/api/projects/{pid}/step2/pile-a",
                        method="POST",
                        payload={"proposal_id": item["proposal_id"], "action": "ACCEPT"},
                    )
                    self.assertEqual(code, 200, res)
                for conflict in res["session"]["step2"]["pile_b_conflicts"]:
                    code, res = _http_json(
                        f"{base}/deliberation/api/projects/{pid}/step2/pile-b",
                        method="POST",
                        payload={
                            "conflict_id": conflict["conflict_id"],
                            "preferred_exit": "COMPROMISE_THIRD_WAY",
                        },
                    )
                    self.assertEqual(code, 200, res)
                code, res = _http_json(f"{base}/deliberation/api/projects/{pid}/step2/merge", method="POST", payload={})
                self.assertEqual(code, 200, res)
                code, res = _http_json(f"{base}/deliberation/api/projects/{pid}/step3/fill", method="POST", payload={})
                self.assertEqual(code, 200, res)
                code, res = _http_json(f"{base}/deliberation/api/projects/{pid}/step4/audit", method="POST", payload={})
                self.assertEqual(code, 200, res)
                code, _ = _http_json(
                    f"{base}/deliberation/api/projects/{pid}/step5/freeze",
                    method="POST",
                    payload={"approved_by": "human_director", "note": "v1.0.0"},
                )
                self.assertEqual(code, 200)
                code, pushed = _http_json(
                    f"{base}/api/studio/handoff-to-orchestrator",
                    method="POST",
                    payload={"project_id": pid},
                )
                self.assertEqual(code, 200, pushed)

                req_id = next(tid for tid in pushed["session"]["tasks"].keys() if tid.startswith("SYS-"))
                code, cr_res = _http_json(
                    f"{base}/api/studio/cr-to-deliberation",
                    method="POST",
                    payload={
                        "project_id": pid,
                        "schema_version": "change_request/v2",
                        "trigger_source": "verification_escalation",
                        "impacted_req_ids": [req_id],
                        "problem_statement": "接缝 XINTEG-01 持续冲突，超出二层可调范围",
                        "requested_delta": "拆分事件触发条件并放宽判定窗口",
                        "delta_tier": "TIER_A_LOCAL_TUNING",
                        "unachievable_or_conflicting": [
                            {"clause_id": "CL-01", "reason": "双系统互斥写入"}
                        ],
                        "proven_capabilities": [
                            {"capability": "主循环运行", "evidence_level": "verified_in_integration"}
                        ],
                        "recommended_l1_options": [
                            {"option_id": "OPT-1", "summary": "解耦状态字段"}
                        ],
                        "auto_submit": True,
                    },
                )
                self.assertEqual(code, 200, cr_res)
                self.assertEqual(cr_res["change_request"]["schema_version"], "change_request/v2")
                prefill = cr_res["prefill_rfc"]
                self.assertEqual(prefill["schema_version"], "change_request/v2")
                self.assertEqual(len(prefill["unachievable_or_conflicting"]), 1)
                self.assertEqual(len(prefill["proven_capabilities"]), 1)
                self.assertEqual(len(prefill["recommended_l1_options"]), 1)
                self.assertTrue(cr_res["submitted"])
                self.assertEqual(cr_res["deliberation_session"]["spec_version"], "v1.1.0")
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

    def test_integration_snapshot_and_total_merger_projection_fields(self) -> None:
        # 1) IntegrationSnapshot projection omits empty fields and preserves populated ones
        empty_snap = IntegrationSnapshot(
            state=TotalIntegrationState.COLLECTING,
            counts=PackageCounts(),
        )
        empty_proj = empty_snap.to_projection()
        self.assertNotIn("completion_blockers", empty_proj)
        self.assertNotIn("missing_expected_groups", empty_proj)
        self.assertNotIn("packages", empty_proj)

        full_snap = IntegrationSnapshot(
            state=TotalIntegrationState.COLLECTING,
            counts=PackageCounts(dirty=1),
            completion_blockers={"dirty_groups": ["TG-BOOTSTRAP-TECH"]},
            missing_expected_groups=["TG-GDD-M01-CORE"],
            packages=[
                {
                    "group_id": "TG-BOOTSTRAP-TECH",
                    "status": "DIRTY",
                    "dirty": True,
                    "promotion_pending": False,
                }
            ],
        )
        full_proj = full_snap.to_projection()
        self.assertEqual(full_proj["missing_expected_groups"], ["TG-GDD-M01-CORE"])
        self.assertEqual(full_proj["completion_blockers"]["dirty_groups"], ["TG-BOOTSTRAP-TECH"])
        self.assertEqual(full_proj["packages"][0]["status"], "DIRTY")

        # 2) Real TotalMerger._snapshot exposes packages & completion_blockers
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            merger = TotalMerger(
                root / "state",
                db_path=root / "total.db",
                require_published_plan=False,
                release_plan_provider=lambda pid, sv: {
                    "groups": {"TG-BOOTSTRAP-TECH": {}, "TG-GDD-M01-CORE": {}}
                },
            )
            merger.store.ensure_integration(
                "p-proj",
                "v1.0.0",
                str(merger.repo_path("p-proj", "v1.0.0")),
                state=TotalIntegrationState.COLLECTING.value,
            )
            merger.store.update_integration(
                "p-proj",
                "v1.0.0",
                expected_groups=["TG-BOOTSTRAP-TECH", "TG-GDD-M01-CORE"],
            )
            merger.store.insert_package(
                {
                    "project_id": "p-proj",
                    "spec_version": "v1.0.0",
                    "group_id": "TG-BOOTSTRAP-TECH",
                    "attempt": 1,
                    "package_sha256": "a" * 64,
                    "status": TotalPackageStatus.DIRTY.value,
                    "failure": {"code": "UPSTREAM_CHANGED", "detail": "tech updated"},
                }
            )
            proj = merger.snapshot_projection("p-proj", "v1.0.0")
            self.assertIn("packages", proj)
            self.assertEqual(proj["packages"][0]["group_id"], "TG-BOOTSTRAP-TECH")
            self.assertEqual(proj["packages"][0]["status"], "DIRTY")
            self.assertFalse(proj["packages"][0]["promotion_pending"])
            self.assertEqual(proj["packages"][0]["failure"]["code"], "UPSTREAM_CHANGED")
            self.assertEqual(proj.get("missing_expected_groups"), ["TG-BOOTSTRAP-TECH", "TG-GDD-M01-CORE"])
            self.assertIn("completion_blockers", proj)
            self.assertTrue(any("dirty" in str(k).lower() for k in proj["completion_blockers"].keys()))

    def test_single_canonical_ccr_route_contract(self) -> None:
        server_src = (REPO_ROOT / "orchestrator" / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("/ccrs", server_src)
        self.assertNotIn("/acceptance-contract/changes/", server_src)
        self.assertIn("/execution/criteria-change-requests", server_src)

        engine_src = (REPO_ROOT / "orchestrator" / "engine.py").read_text(encoding="utf-8")
        for removed in (
            "def get_ccrs(",
            "def submit_project_ccr(",
            "def decide_project_ccr(",
            "def revoke_project_contract_adjustment(",
        ):
            self.assertNotIn(removed, engine_src)

        app_js = (REPO_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        for removed in (
            "/ccrs",
            "ccrsData",
            "pendingCcrs",
            "decideStageBCcr",
            "submitNewStageBCcr",
            "revokeContractAdjustment",
        ):
            self.assertNotIn(removed, app_js)
        self.assertIn("/execution/criteria-change-requests", app_js)
        self.assertIn("expected_plan_sha256", app_js)
        self.assertIn("expected_acceptance_basis_sha256", app_js)

    def test_g2_dispatch_blockers_and_job_conflict_recovery_contract(self) -> None:
        app_js = (REPO_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        index_html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertRegex(index_html, r"app\.js\?v=\d+\.\d+\.\d+")
        for token in (
            "normalizeDispatchBlockers",
            "applyDispatchOutcomeToG2State",
            "presentDispatchResult",
            "getDispatchedRunningGroups",
            "waiting_pilot",
            "runExclusiveControlJob",
            "attachActiveControlJob",
            "ERR_JOB_CONFLICT",
            "active_job_id",
            "/control-jobs",
            "syncControlActionButtons",
        ):
            self.assertIn(token, app_js)

    def test_unified_project_sync_and_refresh_persistence_contract(self) -> None:
        studio_js = (REPO_ROOT / "studio_frontend" / "app.js").read_text(encoding="utf-8")
        studio_html = (REPO_ROOT / "studio_frontend" / "index.html").read_text(encoding="utf-8")
        delib_js = (REPO_ROOT / "deliberation_frontend" / "app.js").read_text(encoding="utf-8")
        delib_html = (REPO_ROOT / "deliberation_frontend" / "index.html").read_text(encoding="utf-8")
        l2_js = (REPO_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

        self.assertRegex(studio_html, r"app\.js\?v=\d+\.\d+\.\d+")
        self.assertRegex(studio_html, r"styles\.css\?v=\d+\.\d+\.\d+")
        self.assertIn("studio-live-strip", studio_html)
        self.assertIn("studio-attention-modal", studio_html)
        self.assertIn("pollActiveProjectLive", studio_js)
        self.assertIn("renderAttentionModal", studio_js)
        self.assertIn("failover-model", studio_js)
        self.assertRegex(delib_html, r"app\.js\?v=\d+\.\d+\.\d+")
        for mp_token in ("mp-pool-card", "mp-apply-inline", "mp-model-search", "dirty-apply-bar", "mp-probe-visible"):
            self.assertIn(mp_token, studio_js)
        self.assertIn("startL1SyncPolling", delib_js)
        self.assertIn("pollL1BackendOnce", delib_js)
        self.assertIn("enqueuePileB", delib_js)
        self.assertIn("renderL2ActionBar", l2_js)
        self.assertIn("startL2FallbackPolling", l2_js)
        for src in (studio_js, delib_js, l2_js):
            self.assertIn("rjgc_studio_active_project_v1", src)
        self.assertIn("setActiveProject", studio_js)
        self.assertIn("rjgc_studio_active_layer_v1", studio_js)
        self.assertIn("pickMostRecentProject", delib_js)
        self.assertIn("rjgc_l1_view_prefs_v1", delib_js)
        self.assertIn("pickPreferredProjectId", l2_js)
        self.assertIn("rjgc_l2_view_prefs_v1", l2_js)
        self.assertIn("renderL2SyncNotice", l2_js)

    def test_l3_loading_prestage_and_rework_ui_contract(self) -> None:
        exec_js = (REPO_ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        l2_js = (REPO_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        l2_css = (REPO_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
        studio_js = (REPO_ROOT / "studio_frontend" / "app.js").read_text(encoding="utf-8")

        for token in (
            "exec-top-loading-bar",
            "exec-loading-card",
            "exec-working-banner",
            "_isNotYetInL3Error",
            "_renderPreL3GuideCard",
            "exec-prestage-card",
            "goto_l2",
            "force_rework_pending",
            "studio:refresh-execution",
        ):
            self.assertIn(token, exec_js)
        # Ensure refresh() renders before awaiting refreshAux (no initial render waterfall)
        self.assertNotIn("snapshot = data;\n        await refreshAux(current);", exec_js)
        self.assertNotIn("snapshot = data;\r\n        await refreshAux(current);", exec_js)

        for token in (".exec-prestage-card", ".exec-loading-card", ".exec-working-banner", ".exec-btn-loading"):
            self.assertIn(token, l2_css)

        for token in ("force_rework_pending: true", "reset_retries: true", "optimisticBusy", "待排程派发"):
            self.assertIn(token, studio_js)

        # EXECUTION_ENTRY fast-path opens executionBoard without waiting for loadEnginePlugins
        boot_idx = l2_js.index("async function bootstrap()")
        boot_block = l2_js[boot_idx : boot_idx + 2800]
        self.assertLess(boot_block.index("if (EXECUTION_ENTRY)"), boot_block.index("loadEnginePlugins()"))

        # Live game window must strictly isolate to current project (never fall back to release/html5 xiyou packages)
        rpw_idx = exec_js.index("async function resolvePlayWindowUrl(")
        rpw_end = exec_js.index("function ensureLiveHost()", rpw_idx)
        rpw_block = exec_js[rpw_idx:rpw_end]
        self.assertNotIn("/api/playwindow/packages", rpw_block)
        self.assertIn("live-preview", rpw_block)
        self.assertIn('liveFrame.src = "about:blank"', exec_js)

        # Live-mode entrypoints must not unconditionally auto-load xiyou fixture
        for entry_name in ("execution_app.py", "studio_app.py", "app.py"):
            src = (REPO_ROOT / entry_name).read_text(encoding="utf-8")
            self.assertNotIn("\n        elif default_v1.is_dir():", src)
            self.assertNotIn("\n        elif default_v1_exec.is_dir():", src)
            self.assertNotIn("\n    elif not o_engine.list_projects() and default_v1.exists():", src)
            self.assertNotIn("\n        elif not engine.list_projects() and default_v1.exists():", src)


if __name__ == "__main__":
    unittest.main()

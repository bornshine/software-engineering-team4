"""End-to-end tests for:
1. Dynamic local model discovery (Magpie on/off, Ollama, local CLIs) & per-agent 3-layer recommendations
2. Extensible Game Engine Plugin module (discovery, hot-reload, error isolation, scaffolding, L2/L3 hooks)
3. L1 -> Model Sync -> L2 Orchestration Auto-Start -> L3 Execution Autorun full pipeline
4. Unified 3-layer Studio portal endpoints & static assets
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from engine_plugins.registry import EnginePluginRegistry
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from model_library import ModelPoolStore
from orchestrator.engine import OrchestratorEngine
from se_llm.discovery import probe_magpie_gateway, probe_ollama
from studio.server import StudioHTTPServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_req(url: str, *, method: str = "GET", payload: Dict[str, Any] | None = None) -> Tuple[int, bytes]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=20) as resp:
            return resp.status, resp.read()
    except HTTPError as exc:
        return exc.code, exc.read()


def _http_json(url: str, *, method: str = "GET", payload: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
    code, raw = _http_req(url, method=method, payload=payload)
    return code, json.loads(raw.decode("utf-8"))


class _FakeGatewayHandler(BaseHTTPRequestHandler):
    models_payload: Dict[str, Any] = {"data": []}
    ollama_payload: Dict[str, Any] = {"models": []}

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.endswith("/models"):
            body = json.dumps(self.models_payload).encode("utf-8")
        elif self.path.endswith("/api/tags"):
            body = json.dumps(self.ollama_payload).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestIntegratedFeatures(unittest.TestCase):
    def test_01_dynamic_local_model_discovery_magpie_on_off_and_3layer_recommendations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. 真实探测：开启模拟本地 Magpie 与 Ollama 端口，再关闭验证「关闭后扫描不到」
            class _H(_FakeGatewayHandler):
                models_payload = {
                    "data": [
                        {"id": "auto/deepseek-v4.1-flash"},
                        {"id": "auto/kimi-k3.1-pro"},
                        {"id": "auto/glm-5.4"},
                    ]
                }
                ollama_payload = {"models": [{"name": "qwen2.5-coder:14b"}]}

            gw = ThreadingHTTPServer(("127.0.0.1", 0), _H)
            port = gw.server_port
            th = threading.Thread(target=gw.serve_forever, daemon=True)
            th.start()
            try:
                mp_on = probe_magpie_gateway(f"http://127.0.0.1:{port}/v1", timeout=1.0)
                self.assertTrue(mp_on["running"])
                self.assertEqual(len(mp_on["models"]), 3)

                ol_on = probe_ollama(f"http://127.0.0.1:{port}", timeout=1.0)
                self.assertTrue(ol_on["running"])
                self.assertEqual(ol_on["models"], ["qwen2.5-coder:14b"])
            finally:
                gw.shutdown()
                gw.server_close()
                th.join(timeout=3)

            # 关闭网关后再次探测：绝不能扫描到反代模型
            mp_off = probe_magpie_gateway(f"http://127.0.0.1:{port}/v1", timeout=0.4)
            self.assertFalse(mp_off["running"])
            self.assertEqual(mp_off["models"], [])

            # 2. 动态模型池：无运行网关/CLI 时绝不硬编码塞入假 Magpie 模型
            # 本用例显式放开 CLI/贵模型/非 magpie 过滤，用于验证多来源发现与推荐机制；
            # 默认过滤契约（不带 CLI、不用贵模型）见 test_model_pool.py。
            pool = ModelPoolStore(
                root / "_model_pool.json",
                auto_discover=False,
                allow_cli=True,
                exclude_expensive=False,
                allow_non_magpie=True,
            )
            empty_snap = pool.refresh_local_models(
                discovery_override={
                    "scanned_at": "2026-12-16T00:00:00Z",
                    "sources": [{"id": "magpie", "name": "Magpie", "kind": "gateway", "running": False, "model_count": 0}],
                    "discovered_models": [],
                    "clis": [],
                    "magpie": {"running": False, "models": []},
                    "env_keys": {},
                },
                save=True,
            )
            self.assertEqual(empty_snap["models"], [])
            self.assertFalse(empty_snap["diagnostics"]["has_live_models"])
            self.assertTrue(len(empty_snap["diagnostics"]["warnings"]) >= 1)

            # 3. 打开网关 + 发现本地 CLI 后刷新：三层所有 Agent 均给出 Top-N 推荐（含 CLI）
            live_snap = pool.refresh_local_models(
                discovery_override={
                    "scanned_at": "2026-12-16T00:01:00Z",
                    "sources": [],
                    "discovered_models": [
                        {"id": "magpie::auto/deepseek-v4.1-flash", "adapter": "api", "provider": "magpie", "model": "auto/deepseek-v4.1-flash", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie 本地反代网关"},
                        {"id": "magpie::auto/glm-5.4", "adapter": "api", "provider": "magpie", "model": "auto/glm-5.4", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie 本地反代网关"},
                        {"id": "ollama::qwen2.5-coder:14b", "adapter": "api", "provider": "compatible", "model": "qwen2.5-coder:14b", "api_base": "http://127.0.0.1:11434/v1", "api_key_env": "OLLAMA_API_KEY", "source_id": "ollama", "source_name": "Ollama 本地模型服务"},
                        {"id": "cli::codex-cli", "adapter": "cli", "provider": "codex-cli", "runtime": "codex-cli", "model": "", "api_key_env": "OPENAI_API_KEY", "source_id": "cli:codex-cli", "source_name": "Codex CLI (本地)", "source_kind": "cli"},
                        {"id": "cli::claude-cli", "adapter": "cli", "provider": "claude-cli", "runtime": "claude-cli", "model": "", "api_key_env": "ANTHROPIC_API_KEY", "source_id": "cli:claude-cli", "source_name": "Claude CLI (本地)", "source_kind": "cli"},
                    ],
                    "clis": [],
                    "magpie": {"running": True, "models": ["auto/deepseek-v4.1-flash", "auto/glm-5.4"]},
                    "env_keys": {},
                },
                save=True,
            )
            self.assertEqual(len(live_snap["models"]), 5)
            self.assertEqual(live_snap["diagnostics"]["enabled_cli_models"], 2)
            by_layer = live_snap["routing_by_layer"]
            self.assertEqual(len(by_layer["deliberation"]), 15)
            # v6：L2 编排层有两个独立工种 —— 独立 QA 验收官 + DAG 架构师（模块化拆分/跨模块联调编排，可单独配模型）
            self.assertEqual(len(by_layer["orchestrator"]), 2)
            orch_keys = {row["key"] for row in by_layer["orchestrator"]}
            self.assertIn("orch::ROLE_QA_INTEG", orch_keys)
            self.assertIn("orch::ROLE_DAG_ARCHITECT", orch_keys)
            self.assertEqual(len(by_layer["execution"]), 11)
            exec_keys = {row["key"] for row in by_layer["execution"]}
            self.assertIn("exec::total_qa", exec_keys)
            # 每个工作 Agent 都有基于本地模型的 Top-3 推荐及推荐理由
            for row in live_snap["all_routing"]:
                self.assertGreaterEqual(len(row["recommendations"]), 3)
                self.assertTrue(row["reason"])
            # 再次关闭 Magpie 并刷新：Magpie 模型立刻消失，本地 Ollama & CLI 仍保留
            after_close = pool.refresh_local_models(
                discovery_override={
                    "scanned_at": "2026-12-16T00:02:00Z",
                    "sources": [],
                    "discovered_models": [
                        {"id": "cli::codex-cli", "adapter": "cli", "provider": "codex-cli", "runtime": "codex-cli", "model": "", "api_key_env": "OPENAI_API_KEY", "source_id": "cli:codex-cli", "source_name": "Codex CLI (本地)", "source_kind": "cli"},
                    ],
                    "clis": [],
                    "magpie": {"running": False, "models": []},
                    "env_keys": {},
                },
                save=True,
            )
            self.assertEqual([m["id"] for m in after_close["models"]], ["cli::codex-cli"])

    def test_02_game_engine_plugin_discovery_isolation_scaffold_and_l2_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "plugins" / "engines"
            pdir.mkdir(parents=True)

            # 放一个故意损坏的外部插件目录：必须隔离报错，不影响主注册中心
            broken = pdir / "broken-engine"
            broken.mkdir()
            (broken / "plugin.yaml").write_text("plugin_id: INVALID ID!!\nname: Bad\n", encoding="utf-8")

            reg = EnginePluginRegistry(
                base_dir=REPO_ROOT,
                plugin_dirs=[pdir],
                settings_path=root / "_plugins.json",
                auto_discover=True,
            )
            snap = reg.get_snapshot(probe_env=True)
            self.assertEqual(snap["default_plugin_id"], "web-canvas-ts")
            self.assertEqual(len(snap["plugins"]), 1)
            self.assertEqual(len(snap["load_errors"]), 1)

            # 一键脚手架生成一个外部引擎插件（如 godot4-2d）并立即热加载
            sc = reg.scaffold_plugin(
                "godot4-2d",
                name="Godot 4 (2D / GDScript)",
                engine_family="godot",
                default_platform="desktop",
                default_language="gdscript",
                default_render="godot_2d",
                target_root=pdir,
            )
            self.assertEqual(sc["plugin_id"], "godot4-2d")
            self.assertTrue((pdir / "godot4-2d" / "plugin.yaml").is_file())
            self.assertTrue((pdir / "godot4-2d" / "plugin.py").is_file())
            godot_plugin = reg.get("godot4-2d")
            self.assertIsNotNone(godot_plugin)
            assert godot_plugin is not None
            self.assertEqual(godot_plugin.manifest().default_language, "gdscript")

            # 设置默认引擎与启停控制
            reg.set_default("godot4-2d")
            self.assertEqual(reg.default_plugin_id, "godot4-2d")
            reg.set_enabled("godot4-2d", False)
            self.assertEqual(reg.default_plugin_id, "web-canvas-ts")
            self.assertIsNone(reg.get("godot4-2d"))

    def test_03_l1_finish_auto_starts_l2_orchestration_and_syncs_l3_http_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. 启动独立 HTTP 协议桥 L3 执行服务器
            exec_rt = StandaloneExecutionRuntime(
                {"state_root": str(root / "exec"), "execution_http_bridge": True, "handoff_root": str(root / "handoff"),
                 # Legacy E8 roundtrip test: orchestrator owns integration.
                 "integration_owner": "orchestrator"},
                base_dir=REPO_ROOT,
                force_mock=True,
            )
            exec_srv = ExecutionHTTPServer(("127.0.0.1", 0), exec_rt, REPO_ROOT / "frontend")
            exec_url = f"http://127.0.0.1:{exec_srv.server_port}"
            exec_th = threading.Thread(target=exec_srv.serve_forever, daemon=True)
            exec_th.start()

            # 2. 启动 Studio（L1 + L2 + HTTP 代理 -> L3）
            d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
            d_cfg.update(
                state_root=str(root / "delib"),
                memory_root=str(root / "mem"),
                handoff_root=str(root / "handoff"),
            )
            o_cfg: Dict[str, Any] = {
                "handoff_root": str(root / "handoff"),
                "state_root": str(root / "orch"),
                "workspace_root": str(root / "ws"),
                "execution_url": exec_url,
                "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
            }
            d_eng = DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)
            o_eng = OrchestratorEngine(o_cfg, base_dir=REPO_ROOT, force_mock=True, integration_owner="orchestrator")
            studio_srv = StudioHTTPServer(
                ("127.0.0.1", 0),
                d_eng,
                o_eng,
                studio_frontend_dir=REPO_ROOT / "studio_frontend",
                deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
                orchestrator_frontend_dir=REPO_ROOT / "frontend",
                execution_url=exec_url,
            )
            studio_base = f"http://127.0.0.1:{studio_srv.server_port}"
            studio_th = threading.Thread(target=studio_srv.serve_forever, daemon=True)
            studio_th.start()

            try:
                # 验证统一三层门户静态资源与状态 API
                for p in ("/", "/theme.css", "/styles.css", "/app.js"):
                    c, _ = _http_req(f"{studio_base}{p}")
                    self.assertEqual(c, 200, f"GET {p} failed")
                c, st = _http_json(f"{studio_base}/api/studio/status")
                self.assertEqual(c, 200)
                self.assertEqual(st.get("mode"), "mock", st)
                self.assertTrue(st.get("deliberation_mock"), st)
                self.assertTrue(st.get("orchestrator_mock"), st)
                self.assertTrue(st.get("execution_mock"), st)
                self.assertTrue(st["execution"]["connected"])
                self.assertIn("engine_plugins_summary", st)
                self.assertIn("models_summary", st)

                # 验证引擎插件 HTTP API
                c, ep_snap = _http_json(f"{studio_base}/api/studio/engine-plugins")
                self.assertEqual(c, 200)
                self.assertTrue(any(p["plugin_id"] == "web-canvas-ts" for p in ep_snap["plugins"]))

                # 跑通 L1 Step 0 -> Step 5 定稿
                pid = "e2e-orch-start"
                c, res = _http_json(
                    f"{studio_base}/deliberation/api/projects",
                    method="POST",
                    payload={
                        "project_id": pid,
                        "project_name": "全链路编排启动实测",
                        "input_mode": "form",
                        "seed_idea": "蒸汽朋克钟表匠在停摆城市中借发条能量换取时间倒流",
                        "scope_tier": "micro_2d",
                        "lead_pillars": ["gameplay"],
                        "ideation_mode": "diverge",
                        "preferred_engine_plugin": "web-canvas-ts",
                    },
                )
                self.assertEqual(c, 200, res)
                ps = res["session"]["pillar_states"][0]
                pick = next(card for card in ps["cards"] if not card["destroyed_by_guard"])
                _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step1/tray/add", method="POST", payload={"card_id": pick["card_id"]})
                c, res = _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step1/tray/commit", method="POST", payload={"card_ids": [pick["card_id"]]})
                self.assertEqual(c, 200, res)
                for item in res["session"]["step2"]["pile_a_proposals"]:
                    _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step2/pile-a", method="POST", payload={"proposal_id": item["proposal_id"], "action": "ACCEPT"})
                c, res = _http_json(f"{studio_base}/deliberation/api/projects/{pid}")
                for cf in res["session"]["step2"]["pile_b_conflicts"]:
                    _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step2/pile-b", method="POST", payload={"conflict_id": cf["conflict_id"], "preferred_exit": "COMPROMISE_THIRD_WAY"})
                _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step2/merge", method="POST", payload={})
                _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step3/fill", method="POST", payload={})
                _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step4/audit", method="POST", payload={})
                c, fr = _http_json(f"{studio_base}/deliberation/api/projects/{pid}/step5/freeze", method="POST", payload={"approved_by": "human_director"})
                self.assertEqual(c, 200, fr)
                self.assertEqual(fr["session"]["stage"], "FROZEN")

                # 一键送入第二层并自动启动编排（auto_start=True）！
                c, pushed = _http_json(
                    f"{studio_base}/api/studio/handoff-to-orchestrator",
                    method="POST",
                    payload={"project_id": pid, "auto_start": True},
                )
                self.assertEqual(c, 200, pushed)
                self.assertTrue(pushed["l3_loaded"])
                self.assertTrue(pushed["auto_started"])
                self.assertEqual(pushed["session"]["project_state"], "RUNNING")
                self.assertIn("TG-BOOTSTRAP-TECH", pushed["dispatched_groups"])

                def _post_autorun_and_wait(payload_dict):
                    code, ticket = _http_json(
                        f"{studio_base}/execution/api/projects/{pid}/execution/autorun",
                        method="POST",
                        payload=payload_dict,
                    )
                    self.assertEqual(code, 202, ticket)
                    jid = ticket["job_id"]
                    import time as _time
                    for _ in range(300):
                        jc, job = _http_json(f"{studio_base}/execution/api/projects/{pid}/execution/jobs/{jid}")
                        self.assertEqual(jc, 200, job)
                        if job.get("status") not in ("queued", "running"):
                            return job.get("result") or job
                        _time.sleep(0.05)
                    self.fail(f"autorun job {jid} timed out")

                # 验证 L3 已收到项目与 E1 派单，先以 approve_pending=False 生产并验证产出文件实物预览 API
                ar_rev = _post_autorun_and_wait({"group_id": "TG-BOOTSTRAP-TECH", "approve_pending": False})
                tech_item = ar_rev["snapshot"]["groups"]["TG-BOOTSTRAP-TECH"]["items"]["TECH-001"]
                self.assertIsNotNone(tech_item.get("artifact"))
                first_file = tech_item["artifact"]["files"][0]
                self.assertIn("kind", first_file)
                self.assertGreater(first_file["bytes"], 0)
                from urllib.parse import urlencode
                q = urlencode({"group_id": "TG-BOOTSTRAP-TECH", "task_id": "TECH-001", "path": first_file["path"]})
                fc, fbody = _http_req(f"{studio_base}/execution/api/projects/{pid}/execution/artifact-file?{q}")
                self.assertEqual(fc, 200)
                self.assertGreater(len(fbody), 0)

                # 再自动批准并交付 E8 回 L2！
                ar = _post_autorun_and_wait({"group_id": "TG-BOOTSTRAP-TECH", "approve_pending": True})
                self.assertTrue(ar["delivered"], ar)

                # L2 同步接收 E8 -> 独立验收 -> 激活里程碑 -> TECH-001 SUCCEEDED!
                c, synced = _http_json(f"{studio_base}/orchestrator/api/projects/{pid}/execution/sync", method="POST", payload={})
                self.assertEqual(c, 200, synced)
                self.assertIn("TG-BOOTSTRAP-TECH", synced["received_deliveries"])

                c, rec = _http_json(
                    f"{studio_base}/orchestrator/api/projects/{pid}/execution/receive",
                    method="POST",
                    payload={"group_id": "TG-BOOTSTRAP-TECH"},
                )
                self.assertEqual(c, 200, rec)
                self.assertEqual(rec["verdict"], "TECH_ACCEPTED", rec)
                self.assertEqual(rec.get("verification_mode"), "mock", rec)
                self.assertEqual((rec.get("build_smoke") or {}).get("result"), "NOT_RUN", rec)

                c, act = _http_json(
                    f"{studio_base}/orchestrator/api/projects/{pid}/execution/activate",
                    method="POST",
                    payload={"group_id": "TG-BOOTSTRAP-TECH"},
                )
                self.assertEqual(c, 200, act)
                self.assertEqual(act["status"], "MILESTONE_ACTIVE")
            finally:
                studio_srv.shutdown()
                studio_srv.server_close()
                studio_th.join(timeout=5)
                exec_srv.shutdown()
                exec_srv.server_close()
                exec_th.join(timeout=5)

    def test_04_plan_a_shared_blob_and_e1_auto_load_handoff(self) -> None:
        """方案 A 实测：E1 派单自动加载未预载项目 + HTTP 仅传引用、大文件(>16MiB)走共享目录 BlobStore。"""
        import hashlib
        from se_contracts.protocol import ArtifactBlobStore, decode_artifact_entry, externalize_package_artifacts

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared_dir = root / "shared_blobs"
            shared_dir.mkdir(parents=True, exist_ok=True)

            # 1. 启动空白 L3（故意不预先加载任何项目！），开启方案 A 共享目录
            exec_rt = StandaloneExecutionRuntime(
                {
                    "state_root": str(root / "exec"),
                    "execution_http_bridge": True,
                    "shared_blob_dir": str(shared_dir),
                    "integration_owner": "orchestrator",  # legacy E8 roundtrip
                },
                base_dir=REPO_ROOT,
                force_mock=True,
            )
            self.assertEqual(exec_rt.list_projects(), [])
            self.assertTrue(getattr(exec_rt.service.remote, "shared_blob_mode", False))

            exec_srv = ExecutionHTTPServer(("127.0.0.1", 0), exec_rt, REPO_ROOT / "frontend")
            exec_url = f"http://127.0.0.1:{exec_srv.server_port}"
            exec_th = threading.Thread(target=exec_srv.serve_forever, daemon=True)
            exec_th.start()

            try:
                # 2. L2 单独加载 xiyou-nverguo（不手工调用 L3 /api/projects/load）
                o_eng = OrchestratorEngine(
                    {
                        "state_root": str(root / "orch"),
                        "workspace_root": str(root / "ws"),
                        "execution_url": exec_url,
                        "shared_blob_dir": str(shared_dir),
                        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
                    },
                    base_dir=REPO_ROOT,
                    force_mock=True,
integration_owner="orchestrator")
                self.assertTrue(getattr(o_eng.channel, "shared_blob_mode", False))
                handoff_dir = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
                sess, _mode = o_eng.load_project(handoff_dir)
                pid = sess.project_id
                self.assertEqual(exec_rt.list_projects(), [])  # L3 此时依然未预载该项目

                # 3. L2 确认 G1 并派单：E1 应自动携带 handoff_dir 触发 L3 按需加载并接收任务
                o_eng.apply_gate_decision(pid, "G1", {"action": "confirm", "tech_profile": sess.tech_profile.model_dump(mode="json")})
                disp = o_eng.dispatch_ready_groups(pid)
                self.assertIn("TG-BOOTSTRAP-TECH", disp["dispatched_groups"])
                self.assertIn(pid, exec_rt.list_projects())

                # 4. L3 生产并交付 E8：HTTP 协议拉取的附件必须是轻引用 storage_ref（零内联 content_b64/text）
                ar = exec_rt.autorun_group(pid, group_id="TG-BOOTSTRAP-TECH", approve_pending=True)
                self.assertTrue(ar["delivered"])
                polled = exec_rt.poll_protocol(pid)
                self.assertTrue(polled["messages"])
                e8_msg = next(m for m in polled["messages"] if m["event"]["event_type"] == "task_package_delivered")
                tech_files = e8_msg["attachment"]["artifacts"]["TECH-001"]["files"]
                self.assertTrue(tech_files)
                for fentry in tech_files:
                    self.assertIn("storage_ref", fentry)
                    self.assertNotIn("content_b64", fentry)
                    self.assertNotIn("text", fentry)

                # 5. L2 同步接收、独立验收并合入生效（直接从共享目录读文件本体）
                synced = o_eng.sync_execution(pid)
                self.assertIn("TG-BOOTSTRAP-TECH", synced["received_deliveries"])
                rec = o_eng.receive_e8_package(pid, "TG-BOOTSTRAP-TECH")
                self.assertEqual(rec["verdict"], "TECH_ACCEPTED", rec)
                self.assertEqual(rec.get("verification_mode"), "mock", rec)
                self.assertEqual((rec.get("build_smoke") or {}).get("result"), "NOT_RUN", rec)
                act = o_eng.activate_milestone(pid, "TG-BOOTSTRAP-TECH")
                self.assertEqual(act["status"], "MILESTONE_ACTIVE")

                # 6. 验证超大产物（20 MiB > 16 MiB HTTP 上限）通过方案 A 共享目录外置后，HTTP JSON 仅几百字节
                big_bytes = b"\x55" * (20 * 1024 * 1024)
                big_sha = hashlib.sha256(big_bytes).hexdigest()
                store = ArtifactBlobStore(shared_dir)
                import base64
                pkg = {
                    "items": {
                        "ART-BIG": {
                            "files": [
                                {"path": "game/assets/hero_4k.bin", "sha256": big_sha, "content_b64": base64.b64encode(big_bytes).decode("ascii")}
                            ]
                        }
                    }
                }
                ext = externalize_package_artifacts(pkg, store, force_external=True)
                wire_json = json.dumps(ext).encode("utf-8")
                self.assertLess(len(wire_json), 2048)
                recovered = decode_artifact_entry(ext["items"]["ART-BIG"]["files"][0], blob_store=store)
                self.assertEqual(len(recovered), 20 * 1024 * 1024)
                self.assertEqual(hashlib.sha256(recovered).hexdigest(), big_sha)
            finally:
                exec_srv.shutdown()
                exec_srv.server_close()
                exec_th.join(timeout=5)


if __name__ == "__main__":
    unittest.main()

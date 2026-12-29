from __future__ import annotations

from se_llm.http_limits import MAX_BRIDGE_BYTES, read_body
import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
import threading
from urllib.parse import urlsplit
import yaml

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import Step0FormInput
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from se_contracts.state_owner import own_state_root
from studio.server import StudioHTTPServer


def _probe_execution_mode(execution_url: str) -> str | None:
    """Probe L3 /api/health for effective mode; returns 'live' | 'mock' | 'mixed' | None."""
    parsed = urlsplit(execution_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8081
    conn = HTTPConnection(host, port, timeout=1.5)
    try:
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        raw = read_body(resp, 1.5, MAX_BRIDGE_BYTES)
        if resp.status != 200:
            return None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        mode = str(data.get("effective_mode") or data.get("mode") or "").strip().lower()
        if mode in ("live", "mock", "mixed"):
            return mode
        if mode in ("api", "real"):
            return "live"
        fm = data.get("force_mock")
        if isinstance(fm, bool):
            return "mock" if fm else "live"
        return None
    except Exception:
        return None
    finally:
        conn.close()


def _aggregate_mode(layer_modes: list[str | None]) -> str:
    known = [m for m in layer_modes if m in ("live", "mock", "mixed")]
    if not known:
        return "live"
    has_mock = any(m in ("mock", "mixed") for m in known)
    has_live = any(m in ("live", "mixed") for m in known)
    if has_mock and not has_live:
        return "mock"
    if has_live and not has_mock:
        return "live"
    return "mixed"


def _l3_mode_tag(l3_mode: str | None, *, force_mock: bool = False) -> str:
    """L3 启动标签：只有真正 live 才打 [LIVE]，mock/mixed 绝不冒充真实模式。"""
    tag = {"live": "[LIVE]", "mock": "[MOCK]", "mixed": "[MIXED]"}.get(str(l3_mode or "").strip().lower(), "[UNKNOWN]")
    if tag == "[LIVE]" and force_mock:
        # 状态与锁矛盾时按锁降级，宁可显示 mock 也不误导为真实模式。
        return "[MOCK]"
    return tag


def _startup_mode_lines(
    l1_mode: str | None,
    l2_mode: str | None,
    l3_mode: str | None,
    *,
    l3_force_mock: bool = False,
) -> dict[str, str]:
    """三层启动日志摘要（按各层实际生效模式），供启动 banner 与回归测试共用。"""
    effective_l3 = l3_mode
    if l3_force_mock and str(l3_mode or "").strip().lower() != "mock":
        # L3 被 --mock 锁定时以锁为准，避免日志自相矛盾。
        effective_l3 = "mock"
    overall = _aggregate_mode([l1_mode, l2_mode, effective_l3])
    tag = _l3_mode_tag(l3_mode, force_mock=l3_force_mock)
    note = "（roster 可切换 mock，当前未强制）" if tag == "[LIVE]" else ""
    return {
        "overall": overall,
        "l3_tag": tag,
        "l3_note": note,
        "effective": (
            f"  - Effective modes: L1={l1_mode or 'unknown'} · L2={l2_mode or 'unknown'}"
            f" · L3={effective_l3 or 'unknown'}"
        ),
    }


def _seed_demo_project_if_empty(engine: DeliberationEngine) -> None:
    if engine.list_projects():
        return
    engine.create_project(
        Step0FormInput(
            project_id="xiyou-nverguo",
            project_name="西游 · 女儿国",
            input_mode="form",
            seed_idea="西游记·女儿国：误饮子母河水的七日朝堂问心局，在冷静国主与保守太师间借礼法破局",
            negatives=["禁写实3D重资产", "禁低俗猎奇笑料", "禁纯播片无交互"],
            scope_tier="indie_stylized_2d",
            lead_pillars=["narrative", "gameplay"],
            ideation_mode="diverge",
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="沉静牌桌 · 全链路双层可视化工作台（第一层讨论策划 + 第二层编排执行）"
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听主机 (默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="监听端口 (默认 8080)")
    parser.add_argument("--deliberation-config", default="deliberation_runtime.yaml", help="第一层配置文件路径")
    parser.add_argument("--orchestrator-config", default="orchestrator_runtime.yaml", help="第二层配置文件路径")
    parser.add_argument("--execution-url", default="", help="独立第三层执行服务地址 (如 http://127.0.0.1:8081)")
    parser.add_argument("--shared-blob-dir", default=".shared_artifacts", help="L2/L3 共享产物大文件目录（方案 A）")
    parser.add_argument("--mock", action="store_true", help="强制双层均使用确定性高保真 Mock 底座（零 API Key）")
    parser.add_argument("--demo-seed", action="store_true", help="第一层空工作区时预置西游·女儿国演示项目")
    parser.add_argument("--execution-demo", action="store_true", help="为第二层内置西游项目启用执行层演示")
    parser.add_argument("--execution-template", action="append", metavar="YAML", help="显式加载执行层模板 YAML")
    parser.add_argument("--handoff", type=Path, help="启动时在第二层加载或恢复指定交接包目录")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        import os as _os
        if not any(_os.environ.get(k, "").strip() for k in ("ORCHESTRATOR_API_TOKEN", "SE_ORCHESTRATOR_KEY", "SE_EXECUTION_KEY")):
            parser.error("非本机回环地址启动 Studio 时必须配置 API/协议 Token（ORCHESTRATOR_API_TOKEN / SE_ORCHESTRATOR_KEY / SE_EXECUTION_KEY）。")

    # 1. 初始化第一层讨论引擎
    d_cfg = load_runtime_config(Path(args.deliberation_config), base_dir)

    # 2. 初始化第二层编排引擎
    o_cfg_path = Path(args.orchestrator_config)
    if not o_cfg_path.is_absolute():
        o_cfg_path = base_dir / o_cfg_path
    o_cfg = yaml.safe_load(o_cfg_path.read_text(encoding="utf-8")) if o_cfg_path.exists() else {}
    if args.execution_demo:
        o_cfg["execution_demo"] = True
    if args.execution_template:
        o_cfg["execution_templates"] = [str(Path(p).resolve()) for p in args.execution_template]
    if args.execution_url:
        o_cfg["execution_url"] = args.execution_url
        if args.host not in {"127.0.0.1", "localhost"}:
            parser.error("execution_url HTTP 协议桥仅允许绑定本机回环地址")
    if args.shared_blob_dir:
        sb = Path(args.shared_blob_dir)
        if not sb.is_absolute():
            sb = (base_dir / sb).resolve()
        o_cfg["shared_blob_dir"] = str(sb)
    if "execution_remote" in o_cfg and args.host not in {"127.0.0.1", "localhost"}:
        parser.error("execution_remote 试点仅允许绑定本机回环地址")
    state_root = Path(o_cfg.get("state_root", ".orchestrator/"))
    if not state_root.is_absolute():
        state_root = (base_dir / state_root).resolve()
    with own_state_root(state_root):
        serve(args, base_dir, d_cfg, o_cfg)


def serve(args, base_dir, d_cfg, o_cfg):
    d_engine = DeliberationEngine(d_cfg, base_dir=base_dir, force_mock=args.mock)
    if args.demo_seed:
        _seed_demo_project_if_empty(d_engine)

    # 若未显式传入 --execution-url，自动在本地回环拉起独立 HTTP 协议桥 L3 服务，确保三层开箱互通
    embedded_exec_srv = None
    exec_rt = None
    effective_exec_url = (args.execution_url or "").strip()
    if not effective_exec_url and args.host in {"127.0.0.1", "localhost"}:
        exec_cfg = {
            "state_root": str((base_dir / ".execution_plane").resolve()),
            "execution_http_bridge": True,
            "shared_blob_dir": o_cfg.get("shared_blob_dir") or str((base_dir / ".shared_artifacts").resolve()),
            "execution_demo": bool(args.execution_demo),
        }
        if o_cfg.get("handoff_root"):
            # 嵌入式 L3 必须与 L2 使用同一 handoff 根目录白名单，否则 runtime-root 等隔离目录内的
            # 交接包会在 /api/projects/load 被 ERR_PATH_NOT_ALLOWED 拒绝。
            exec_cfg["handoff_root"] = o_cfg["handoff_root"]
        _o_server_cfg = o_cfg.get("server") if isinstance(o_cfg.get("server"), dict) else {}
        _allowed_handoff_roots = _o_server_cfg.get("allowed_handoff_roots") or o_cfg.get("allowed_handoff_roots")
        if _allowed_handoff_roots:
            exec_cfg["server"] = {
                **(exec_cfg.get("server") if isinstance(exec_cfg.get("server"), dict) else {}),
                "allowed_handoff_roots": list(_allowed_handoff_roots),
            }
        if args.execution_template:
            exec_cfg["execution_templates"] = [str(Path(p).resolve()) for p in args.execution_template]
        exec_rt = StandaloneExecutionRuntime(exec_cfg, base_dir=base_dir, force_mock=args.mock)
        default_v1_exec = base_dir / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
        if args.handoff:
            exec_rt.load_handoff(args.handoff.resolve())
        elif (args.mock or args.demo_seed or args.execution_demo) and default_v1_exec.is_dir():
            exec_rt.load_handoff(default_v1_exec)
        embedded_exec_srv = ExecutionHTTPServer(("127.0.0.1", 0), exec_rt, base_dir / "frontend")
        exec_thread = threading.Thread(target=embedded_exec_srv.serve_forever, daemon=True)
        exec_thread.start()
        effective_exec_url = f"http://127.0.0.1:{embedded_exec_srv.server_port}"
        o_cfg["execution_url"] = effective_exec_url

    o_engine = OrchestratorEngine(o_cfg, base_dir=base_dir, force_mock=args.mock)

    default_v1 = base_dir / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
    if args.handoff:
        o_engine.load_project(args.handoff.resolve())
    elif (args.mock or args.demo_seed or args.execution_demo) and not o_engine.list_projects() and default_v1.exists():
        o_engine.load_project(default_v1)

    # 3. 启动统一轻聚合门户 HTTP 服务（L3 通过 --execution-url 或自动本地 HTTP 协议桥代理）
    bound_port = args.port
    srv = None
    for offset in range(20):
        candidate = args.port + offset
        try:
            srv = StudioHTTPServer(
                (args.host, candidate),
                d_engine,
                o_engine,
                studio_frontend_dir=base_dir / "studio_frontend",
                deliberation_frontend_dir=base_dir / "deliberation_frontend",
                orchestrator_frontend_dir=base_dir / "frontend",
                execution_url=effective_exec_url or None,
            )
            bound_port = candidate
            break
        except OSError:
            continue
    if srv is None:
        if embedded_exec_srv is not None:
            embedded_exec_srv.shutdown()
            embedded_exec_srv.server_close()
        raise RuntimeError(f"无法绑定端口 {args.port}~{args.port + 19}，请通过 --port 指定其他可用端口。")

    l1_mode = "mock" if d_engine.is_mock_mode() else "live"
    l2_mode = "mock" if o_engine.is_mock_mode() else "live"
    if exec_rt is not None:
        l3_mode = exec_rt.effective_mode()
    elif effective_exec_url:
        l3_mode = _probe_execution_mode(effective_exec_url)
    else:
        l3_mode = None
    l3_force_mock = bool(exec_rt is not None and exec_rt.service.force_mock)
    startup = _startup_mode_lines(l1_mode, l2_mode, l3_mode, l3_force_mock=l3_force_mock)
    overall_mode = startup["overall"]
    l3_tag = startup["l3_tag"]
    l3_note = startup["l3_note"]
    print(f"Unified Studio running at http://{args.host}:{bound_port} [{overall_mode}]", flush=True)
    print(startup["effective"], flush=True)
    print(f"  - Layer 1 (Deliberation): http://{args.host}:{bound_port}/deliberation/", flush=True)
    print(f"  - Layer 2 (Orchestrator): http://{args.host}:{bound_port}/orchestrator/", flush=True)
    print(
        f"  - Layer 3 (Execution): http://{args.host}:{bound_port}/execution/ "
        f"(upstream={effective_exec_url or 'none'}) {l3_tag}{l3_note}",
        flush=True,
    )
    print(f"  - Execution screen: http://{args.host}:{bound_port}/screen/", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
        if embedded_exec_srv is not None:
            embedded_exec_srv.shutdown()
            embedded_exec_srv.server_close()


if __name__ == "__main__":
    main()

"""Pure L2 Orchestrator Control Plane entry point."""

from __future__ import annotations

import argparse
from pathlib import Path
import yaml

from orchestrator.engine import OrchestratorEngine
from orchestrator.server import OrchestratorHTTPServer
from se_contracts.state_owner import own_state_root


def main() -> None:
    parser = argparse.ArgumentParser(description="第二层编排器（纯控制面与独立验收面）")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机 (默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="监听端口 (默认 8000)")
    parser.add_argument("--config", default="orchestrator_runtime.yaml", help="运行配置文件路径")
    parser.add_argument("--mock", action="store_true", help="QA 模型强制使用 Mock 模式")
    parser.add_argument("--execution-demo", action="store_true", help="加载内置西游 E1 模板")
    parser.add_argument("--execution-template", action="append", metavar="YAML", help="显式加载 E1 模板")
    parser.add_argument("--execution-url", default="", help="独立 L3 执行层 HTTP 地址 (如 http://127.0.0.1:8081)")
    parser.add_argument("--handoff", type=Path, help="启动时加载指定交接包目录")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = base_dir / cfg_path
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    if args.execution_demo:
        cfg["execution_demo"] = True
    if args.execution_template:
        cfg["execution_templates"] = [str(Path(path).resolve()) for path in args.execution_template]
    if args.execution_url:
        cfg["execution_url"] = args.execution_url

    if "execution_remote" in cfg and args.host not in {"127.0.0.1", "localhost"}:
        parser.error("execution_remote 通道仅允许绑定本机回环地址")

    state_root = Path(cfg.get("state_root", ".orchestrator/"))
    if not state_root.is_absolute():
        state_root = (base_dir / state_root).resolve()

    with own_state_root(state_root):
        engine = OrchestratorEngine(cfg, base_dir=base_dir, force_mock=args.mock)
        default_v1 = base_dir / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
        if args.handoff:
            engine.load_project(args.handoff.resolve())
        elif (args.mock or args.execution_demo) and not engine.list_projects() and default_v1.exists():
            engine.load_project(default_v1)

        srv = OrchestratorHTTPServer((args.host, args.port), engine, base_dir / "frontend")
        mode_tag = "MOCK QA" if engine.is_mock_mode() else "LIVE QA"
        print(
            f"Orchestrator (L2 Control Plane) running at http://{args.host}:{args.port} "
            f"[{mode_tag} | channel={engine.channel.mode}]",
            flush=True,
        )
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    main()

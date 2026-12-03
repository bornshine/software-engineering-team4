from __future__ import annotations

import argparse
from pathlib import Path

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import Step0FormInput
from deliberation.server import DeliberationHTTPServer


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
    parser = argparse.ArgumentParser(description="第一层：讨论层（Deliberation Plane v2.1）沉静牌桌工作台")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机 (默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="监听端口 (默认 8765，与编排器 8000 并行不冲突)")
    parser.add_argument("--config", default="deliberation_runtime.yaml", help="运行配置文件路径")
    parser.add_argument("--mock", action="store_true", help="启用确定性高保真 Mock 底座（零 API 密钥离线完整体验）")
    parser.add_argument("--demo-seed", action="store_true", help="空工作区时预置西游·女儿国演示项目（默认空桌从 Step 0 开始）")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    cfg = load_runtime_config(Path(args.config), base_dir)
    engine = DeliberationEngine(cfg, base_dir=base_dir, force_mock=args.mock)

    if args.demo_seed:
        _seed_demo_project_if_empty(engine)

    frontend_dir = base_dir / "deliberation_frontend"
    bound_port = args.port
    srv = None
    for offset in range(20):
        candidate = args.port + offset
        try:
            srv = DeliberationHTTPServer((args.host, candidate), engine, frontend_dir)
            bound_port = candidate
            break
        except OSError:
            continue
    if srv is None:
        raise RuntimeError(f"无法绑定端口 {args.port}~{args.port + 19}，请通过 --port 指定其他可用端口。")
    mode_tag = "MOCK 仿真模式" if engine.is_mock_mode() else "API+CLI 生产模式"
    print(f"Deliberation Studio running at http://{args.host}:{bound_port} [{mode_tag}]", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()

"""One-command launcher spinning up independent L2 (Orchestrator), L3 (Execution Plane), and Studio portal."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time


def main() -> None:
    parser = argparse.ArgumentParser(description="一键拉起独立解耦的三层服务（L1+L2+L3 + Studio 轻聚合门户）")
    parser.add_argument("--studio-port", type=int, default=8080, help="Studio 统一门户端口 (默认 8080)")
    parser.add_argument("--exec-port", type=int, default=8081, help="独立第三层执行服务端口 (默认 8081)")
    parser.add_argument("--mock", action="store_true", help="Mock 离线仿真模式")
    parser.add_argument("--execution-demo", action="store_true", help="加载内置西游执行模板")
    parser.add_argument("--demo-seed", action="store_true", help="预置第一层演示项目")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    spool_dir = base_dir / ".runtime_spool"
    spool_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.setdefault("SE_ORCHESTRATOR_KEY", secrets.token_hex(32))
    env.setdefault("SE_EXECUTION_KEY", secrets.token_hex(32))

    l3_cmd = [
        sys.executable,
        "-B",
        "execution_app.py",
        "--port",
        str(args.exec_port),
        "--http-bridge",
        *(["--mock"] if args.mock else []),
        *(["--execution-demo"] if args.execution_demo else []),
    ]
    studio_cmd = [
        sys.executable,
        "-B",
        "studio_app.py",
        "--port",
        str(args.studio_port),
        "--execution-url",
        f"http://127.0.0.1:{args.exec_port}",
        *(["--mock"] if args.mock else []),
        *(["--execution-demo"] if args.execution_demo else []),
        *(["--demo-seed"] if args.demo_seed else []),
    ]

    print(f"[run_all] Starting independent L3 Execution Plane on :{args.exec_port} ...", flush=True)
    p_l3 = subprocess.Popen(l3_cmd, cwd=base_dir, env=env)
    time.sleep(1.0)
    print(f"[run_all] Starting Studio Portal (L1 + L2 + proxy -> L3 :{args.exec_port}) on :{args.studio_port} ...", flush=True)
    p_studio = subprocess.Popen(studio_cmd, cwd=base_dir, env=env)

    try:
        while p_l3.poll() is None and p_studio.poll() is None:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for proc in (p_studio, p_l3):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    main()

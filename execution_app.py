"""Independent L3 Execution Plane server entry point (with optional legacy Studio proxy mode)."""

from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import yaml

from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime, is_local_operator
from se_contracts.state_owner import own_state_root


def l3_startup_tag(mode: str | None, *, force_mock: bool = False) -> str:
    """L3 启动标签：按实际生效模式输出，mock/mixed 绝不冒充 [LIVE]。"""
    normalized = str(mode or "").strip().lower()
    if normalized == "mock":
        return "[MOCK] 仿真调试模式（结果不可发布）"
    if normalized == "mixed":
        return "[MIXED] 部分项目 mock（mock 结果不可发布）"
    if normalized == "live" and not force_mock:
        return "[LIVE] 真实模式（roster 可切换 mock，当前未强制）"
    if normalized == "live":
        # 状态与 --mock 锁矛盾时按锁降级，宁可显示 mock 也不误导为真实模式。
        return "[MOCK] 仿真调试模式（结果不可发布）"
    return "[UNKNOWN] 模式未知"


class ExecutionProxy(BaseHTTPRequestHandler):
    """Legacy reverse-proxy handler for forwarding /execution/* and /screen/* to another HTTP backend."""

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def _drain_small_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError):
            return
        if 0 < length <= 1024 * 1024:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def forward(self):
        path = urlsplit(self.path).path
        if self.command == "GET" and path in {"/", "/execution", "/screen"}:
            self.send_response(302)
            self.send_header("Location", "/screen/" if path == "/screen" else "/execution/")
            self.end_headers()
            return
        screen = path == "/screen" or path.startswith("/screen/")
        if not (screen or path.startswith("/execution/")):
            self.send_error(404)
            return
        headers = {name: self.headers[name] for name in ("Accept", "Last-Event-ID") if name in self.headers}
        body = None
        if self.command == "POST":
            if screen:
                self._drain_small_body()
                self.send_error(405, "Read-only execution screen")
                return
            if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                self._drain_small_body()
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 1024 * 1024:
                    raise ValueError
            except ValueError:
                self.send_error(400, "Invalid Content-Length")
                return
            body = self.rfile.read(length)
            headers["Content-Type"] = "application/json"

        connection = HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=120)
        try:
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse()
        except (HTTPException, OSError):
            connection.close()
            self.send_error(502, "Upstream execution backend is unavailable")
            return
        try:
            self.send_response(response.status)
            for name in ("Content-Type", "Content-Length", "Cache-Control", "Location"):
                if response.getheader(name):
                    self.send_header(name, response.getheader(name))
            self.end_headers()
            while data := response.read1(65536):
                self.wfile.write(data)
                self.wfile.flush()
        except (HTTPException, OSError):
            pass
        finally:
            connection.close()


def main():
    parser = argparse.ArgumentParser(description="第三层执行层（Execution Plane）独立服务入口")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机 (默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8081, help="监听端口 (默认 8081)")
    parser.add_argument("--config", default="", help="独立执行层配置文件路径 (YAML/JSON)")
    parser.add_argument("--state-root", default=".execution_plane/", help="独立执行层状态目录 (SQLite 落盘位置)")
    parser.add_argument("--handoff", type=Path, help="启动时预载的不可变交接包目录")
    parser.add_argument("--execution-demo", action="store_true", help="加载内置西游执行模板")
    parser.add_argument("--execution-template", action="append", metavar="YAML", help="显式加载执行模板")
    parser.add_argument("--mock", action="store_true", help="固定 Mock 离线模式")
    parser.add_argument(
        "--http-bridge",
        action="store_true",
        help="启用 HTTP 协议桥，允许远程 L2（--execution-url）通过 E1/E8 协议驱动本执行层",
    )
    parser.add_argument(
        "--shared-blob-dir",
        default="",
        help="L2/L3 共享产物大文件目录（方案 A：HTTP 仅传轻量元数据与引用，大文件落盘共享）",
    )
    parser.add_argument("--proxy-studio-port", type=int, default=0, help="（兼容模式）仅作为代理转发到指定 Studio 端口")
    args = parser.parse_args()

    if args.proxy_studio_port:
        with ThreadingHTTPServer((args.host, args.port), ExecutionProxy) as server:
            server.upstream_port = args.proxy_studio_port
            print(f"执行层代理 http://{args.host}:{server.server_port}/execution/ -> {args.proxy_studio_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return

    base_dir = Path(__file__).resolve().parent
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        import os as _os
        if not any(_os.environ.get(k, "").strip() for k in ("SE_EXECUTION_KEY", "SE_ORCHESTRATOR_KEY", "ORCHESTRATOR_API_TOKEN")):
            parser.error("非本机回环地址启动执行层时必须配置共享密钥/Token（SE_EXECUTION_KEY / SE_ORCHESTRATOR_KEY / ORCHESTRATOR_API_TOKEN）。")
    cfg = {}
    if args.config:
        cpath = Path(args.config)
        if not cpath.is_absolute():
            cpath = base_dir / cpath
        if cpath.is_file():
            cfg = yaml.safe_load(cpath.read_text(encoding="utf-8")) or {}
    config_has_state_root = isinstance(cfg, dict) and bool(cfg.get("state_root"))
    if args.mock and args.state_root == ".execution_plane/" and not config_has_state_root:
        cfg["state_root"] = ".execution_plane_mock/"
        print(
            "[MOCK] 检测到 --mock 且未显式指定 --state-root / 配置 state_root，"
            "已自动隔离状态目录到 .execution_plane_mock/，避免污染真实状态库。",
            flush=True,
        )
    else:
        cfg.setdefault("state_root", args.state_root)
    if args.execution_demo:
        cfg["execution_demo"] = True
    if args.http_bridge:
        cfg["execution_http_bridge"] = True
    if args.shared_blob_dir:
        cfg["shared_blob_dir"] = str(Path(args.shared_blob_dir).resolve())
    if args.execution_template:
        cfg["execution_templates"] = [str(Path(p).resolve()) for p in args.execution_template]
    if ("execution_remote" in cfg or cfg.get("execution_http_bridge")) and args.host not in {"127.0.0.1", "localhost"}:
        parser.error("执行层协议通道仅允许绑定本机回环地址")

    state_root = Path(cfg["state_root"])
    if not state_root.is_absolute():
        state_root = (base_dir / state_root).resolve()

    with own_state_root(state_root):
        runtime = StandaloneExecutionRuntime(cfg, base_dir=base_dir, force_mock=args.mock)
        default_v1 = base_dir / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
        if args.handoff:
            runtime.load_handoff(args.handoff.resolve())
        elif (args.mock or args.execution_demo) and default_v1.is_dir():
            runtime.load_handoff(default_v1)

        with ExecutionHTTPServer((args.host, args.port), runtime, base_dir / "frontend") as server:
            mode_tag = l3_startup_tag(runtime.effective_mode(), force_mock=runtime.service.force_mock)
            print(
                f"Execution Plane (L3) standalone server running at http://{args.host}:{server.server_port}/execution/ "
                f"{mode_tag} (Screen: /screen/)",
                flush=True,
            )
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()

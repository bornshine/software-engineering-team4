"""Serve a separate execution entry point backed by the running Studio."""

from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from orchestrator.server import is_local_operator


class ExecutionProxy(BaseHTTPRequestHandler):
    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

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
                self.send_error(405, "Read-only execution screen")
                return
            if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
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
            self.send_error(502, "Studio backend is unavailable")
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
    parser = argparse.ArgumentParser(description="执行层独立入口，代理同一 Studio 执行后端")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--studio-port", type=int, default=8080)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), ExecutionProxy) as server:
        server.upstream_port = args.studio_port
        print(f"执行层 http://127.0.0.1:{server.server_port}/execution/ · Studio {args.studio_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

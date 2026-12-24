"""Drive the production HTTP handler with HTTP/1.1 bytes, without binding a port."""
import io
import json
import tempfile
import unittest
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane import playwindow
from execution_plane.server import ExecutionRequestHandler


class MemoryConnection:
    def __init__(self, data):
        self.data = data
        self.sent = bytearray()

    def makefile(self, *args):
        return io.BytesIO(self.data)

    def sendall(self, data):
        self.sent.extend(data)


def get(url):
    request = MemoryConnection(
        f"GET {url} HTTP/1.1\r\nHost: localhost\r\nOrigin: null\r\nConnection: close\r\n\r\n".encode())
    ExecutionRequestHandler(request, ("127.0.0.1", 10000), SimpleNamespace(runtime=None))
    response = HTTPResponse(MemoryConnection(request.sent))
    response.begin()
    return response.status, response.headers, response.read()


class PlaywindowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.object(playwindow, "ROOT", self.root))
        self.game = self.root / "release/html5/西游_v1/game"
        for folder in (self.game, self.root / "release/godot-web/door-v2",
                       self.root / "build/godot-web"):
            folder.mkdir(parents=True)
            (folder / "index.html").write_text("<title>Test</title>")
            (folder / "index.wasm").write_bytes(b"wasm")
        self.packages = playwindow.discover_packages()
        self.html = next(p for p in self.packages.values() if p.kind == "html")

    def test_catalogue(self):
        code, headers, body = get("/api/playwindow/packages")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        rows = json.loads(body)["packages"]
        self.assertEqual(len(rows), 3)
        self.assertEqual({p["version_label"] for p in rows}, {"西游_v1", "door-v2", "godot-web"})
        for p in rows:
            self.assertIn(p["id"], self.packages)
            self.assertEqual(p["entry_url"], f"/playwindow/{p['id']}/index.html")
            self.assertEqual(p["signoff"], dict(package_id=p["id"],
                                                version_label=p["version_label"], head=None))

    def test_build_version_changes_identity(self):
        marker = self.root / "build/godot-web/playwindow-version.txt"
        marker.write_text("door-v1-abcd")
        updated = playwindow.discover_packages()
        added, = updated.keys() - self.packages.keys()
        self.assertEqual(updated[added].metadata()["signoff"]["version_label"], "door-v1-abcd")
        old, = self.packages.keys() - updated.keys()
        self.assertEqual(get(self.packages[old].metadata()["entry_url"])[0], 404)

    def test_studio_prefix(self):
        code, _, body = get("/execution/api/playwindow/packages")
        self.assertEqual(code, 200)
        for row in json.loads(body)["packages"]:
            self.assertEqual(get("/execution" + row["entry_url"])[0], 200)

    def test_isolation(self):
        for package in self.packages.values():
            for name in ("index.html", "index.wasm"):
                code, headers, body = get(f"/playwindow/{package.id}/{name}")
                self.assertEqual(code, 200)
                self.assertEqual(headers["Cache-Control"], "no-store")
                if name.endswith(".wasm"):
                    self.assertEqual(headers["Content-Type"], "application/wasm")
                if package.kind == "godot-web":
                    self.assertEqual(headers["Cross-Origin-Opener-Policy"], "same-origin")
                    self.assertEqual(headers["Cross-Origin-Embedder-Policy"], "require-corp")
                else:
                    self.assertNotIn("Cross-Origin-Embedder-Policy", headers)
                    self.assertNotIn("Cross-Origin-Opener-Policy", headers)

    def test_paths(self):
        for path in ("../secret", "/etc/passwd", "C:/secret", "..\\secret", "src/../index.html"):
            with self.assertRaises(ValueError):
                playwindow.resolve_file(self.html, path)
        for path in ("../secret", "%2e%2e%2fsecret", "%2fetc/passwd", "..%5Csecret", "missing"):
            self.assertEqual(get(f"/playwindow/{self.html.id}/{path}")[0], 404)

    def test_symlinks(self):
        secret = self.root / "secret"
        secret.write_text("outside")
        try:
            (self.game / "link").symlink_to(secret)
            (self.game.parent.parent / "alias").symlink_to(self.game.parent, target_is_directory=True)
        except OSError as exc:
            # Windows 未授予 SeCreateSymbolicLinkPrivilege（WinError 1314）时
            # 无法构造软链夹具；这是环境能力缺失，不是产品断言失败。
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("当前 Windows 会话无符号链接权限，无法构造软链夹具")
            raise
        self.assertEqual(playwindow.discover_packages(), self.packages)
        self.assertEqual(get(f"/playwindow/{self.html.id}/link")[0], 404)

    def test_modules(self):
        (self.game / "src").mkdir()
        (self.game / "src/main.js").write_bytes(b"export default 42")
        code, headers, data = get(f"/playwindow/{self.html.id}/src/main.js?v=1")
        self.assertEqual((code, data), (200, b"export default 42"))
        self.assertEqual(headers["Content-Type"], "text/javascript")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "null")


if __name__ == "__main__":
    unittest.main()

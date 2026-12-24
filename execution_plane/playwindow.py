"""Read-only catalogue of complete, locally installed game packages."""
import hashlib
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Package:
    id: str
    kind: str
    title: str
    version_label: str
    directory: Path
    entry: str = "index.html"

    def metadata(self):
        return dict(id=self.id, kind=self.kind, title=self.title,
                    version_label=self.version_label, entry=self.entry,
                    entry_url=f"/playwindow/{self.id}/{self.entry}",
                    signoff=dict(package_id=self.id, version_label=self.version_label, head=None))


def resolve_file(package, relative):
    if (any(part in ("", ".", "..") for part in relative.split("/"))
            or any(c in "\\:" or ord(c) < 32 for c in relative)):
        raise ValueError("Invalid package path")
    path = (package.directory / relative).resolve(strict=True)
    if not path.is_relative_to(package.directory) or not path.is_file():
        raise ValueError("Outside package")
    mime = {".wasm": "application/wasm", ".js": "text/javascript",
            ".mjs": "text/javascript"}.get(path.suffix)
    return path, mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def discover_packages(root=None):
    root = (root or ROOT).resolve()
    packages = {}
    for kind, pattern in (("html", "release/html5/*/game/index.html"),
                          ("godot-web", "release/godot-web/*/index.html"),
                          ("godot-web", "build/godot-web/index.html")):
        for index in sorted(root.glob(pattern), reverse=True):
            try:
                # Reject links even at the release, version and game directory levels.
                if index.resolve(strict=True) != index or not index.is_file():
                    continue
                label = (index.parents[1] if kind == "html" else index.parent).name
                key = index.relative_to(root).as_posix()
                if key == "build/godot-web/index.html":
                    marker = index.with_name("playwindow-version.txt")
                    if not marker.is_symlink() and marker.is_file():
                        with marker.open(encoding="utf-8", errors="replace") as stream:
                            label = stream.read(320).strip() or label
                        key += ":" + label
                slug = re.sub("[^a-z0-9]+", "-", label.lower()).strip("-")[:64]
                pid = f"{kind}-{slug or 'game'}-{hashlib.sha256(key.encode()).hexdigest()[:12]}"
                with index.open(encoding="utf-8", errors="replace") as stream:
                    title = re.search(r"<title>([^<]+)</title>", stream.read(8192), re.I)
                packages[pid] = Package(pid, kind, title[1].strip() if title else label,
                                        label, index.parent)
            except (OSError, RuntimeError):
                continue
    return packages

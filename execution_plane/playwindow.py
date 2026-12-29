"""Read-only catalogue of complete, locally installed game packages."""
import hashlib
import json
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
_MANIFEST_CANDIDATES = ("manifest.json", "release_manifest.json", "final_delivery.json")
_DIR_PROJECT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_(.+?)_(?:v?\d+\.\d+(?:\.\d+)*)(?:_|$)")
_DIR_PROJECT_FALLBACK_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_([^_]+)_")


def _extract_project_id(index: Path, kind: str, label: str, root: Path) -> str:
    """Resolve project_id from package manifests first, then release directory naming."""
    search_dirs = [index.parent]
    if kind == "html" and len(index.parents) > 1 and index.parents[1].is_relative_to(root):
        search_dirs.append(index.parents[1])
    for folder in search_dirs:
        for name in _MANIFEST_CANDIDATES:
            candidate = folder / name
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                if candidate.resolve(strict=True) != candidate:
                    continue
                payload = json.loads(candidate.read_text(encoding="utf-8", errors="replace"))
            except (OSError, RuntimeError, ValueError):
                continue
            if isinstance(payload, dict):
                raw = payload.get("project_id")
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
    match = _DIR_PROJECT_RE.match(label) or _DIR_PROJECT_FALLBACK_RE.match(label)
    if match:
        return match.group(1).strip()
    return ""


@dataclass(frozen=True)
class Package:
    id: str
    kind: str
    title: str
    version_label: str
    directory: Path
    entry: str = "index.html"
    project_id: str = ""

    def metadata(self):
        return dict(id=self.id, kind=self.kind, title=self.title,
                    version_label=self.version_label, entry=self.entry,
                    project_id=self.project_id,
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


def discover_packages(root=None, *, project_id: Optional[str] = None):
    root = (root or ROOT).resolve()
    target_project_id = str(project_id or "").strip()
    discovered = []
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
                resolved_project_id = _extract_project_id(index, kind, label, root)
                if target_project_id and resolved_project_id != target_project_id:
                    continue
                slug = re.sub("[^a-z0-9]+", "-", label.lower()).strip("-")[:64]
                pid = f"{kind}-{slug or 'game'}-{hashlib.sha256(key.encode()).hexdigest()[:12]}"
                with index.open(encoding="utf-8", errors="replace") as stream:
                    title = re.search(r"<title>([^<]+)</title>", stream.read(8192), re.I)
                try:
                    mtime_ns = index.stat().st_mtime_ns
                except OSError:
                    mtime_ns = 0
                pkg = Package(
                    pid,
                    kind,
                    title[1].strip() if title else label,
                    label,
                    index.parent,
                    project_id=resolved_project_id,
                )
                discovered.append(((label, mtime_ns), pid, pkg))
            except (OSError, RuntimeError):
                continue
    discovered.sort(key=lambda item: item[0], reverse=True)
    return {pid: pkg for _, pid, pkg in discovered}

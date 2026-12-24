from __future__ import annotations

from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT_FILE = BASE / "红章断桥_器械截获与运输护送_试玩版.html"


def build() -> Path:
    html = (BASE / "index.html").read_text(encoding="utf-8")
    css = (BASE / "styles.css").read_text(encoding="utf-8")

    scripts = [
        "js/spec.js",
        "js/audio.js",
        "js/engine.js",
        "js/renderer.js",
        "js/main.js",
    ]
    bundled_js_parts = []
    for rel in scripts:
        code = (BASE / rel).read_text(encoding="utf-8")
        bundled_js_parts.append(f"// === {rel} ===\n{code}")
        html = html.replace(f'  <script src="{rel}"></script>\n', "")

    html = html.replace(
        '  <link rel="stylesheet" href="styles.css" />',
        f"  <style>\n{css}\n  </style>",
    )
    inline_script = "  <script>\n" + "\n\n".join(bundled_js_parts) + "\n  </script>\n</body>"
    html = html.replace("</body>", inline_script)
    OUT_FILE.write_text(html, encoding="utf-8")
    return OUT_FILE


if __name__ == "__main__":
    out = build()
    print(f"Built standalone HTML: {out} ({out.stat().st_size} bytes)")

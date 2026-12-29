# -*- coding: utf-8 -*-
"""Scopes legacy reference stylesheets into frontend_v2/src/styles/legacy.

The product plan requires a 1:1 visual replication of the legacy Quiet Card Table
UI while removing iframes and wiring the React SPA to the clean /api/v1 backend.
This script isolates each legacy layer's CSS by prefixing selectors with a scope
class so L1/L2/Architecture legacy styles can coexist in one document.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "frontend_v2" / "src" / "styles" / "legacy"


def strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def split_selectors(sel: str) -> list[str]:
    out, start, depth, quote, i = [], 0, 0, "", 0
    while i < len(sel):
        ch = sel[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            out.append(sel[start:i].strip())
            start = i + 1
        i += 1
    out.append(sel[start:].strip())
    return [s for s in out if s]


def prefix_selector(selector: str, scope: str) -> str | None:
    s = selector.strip()
    if not s:
        return None
    if s in {"html", "body", ":root", "*"}:
        return None
    if re.match(r"^(html|body)(?=$|[.\s:#\[])", s):
        s = re.sub(r"^(html|body)", scope, s, count=1)
        s = re.sub(r"^" + re.escape(scope) + r"\s+(html|body)\b", scope, s)
        return s
    if s.startswith(scope):
        return s
    return f"{scope} {s}"


def transform_selectors(prelude: str, scope: str) -> str | None:
    transformed = []
    for sel in split_selectors(prelude):
        p = prefix_selector(sel, scope)
        if p:
            transformed.append(p)
    return ", ".join(transformed) if transformed else None


def find_matching_brace(text: str, open_idx: int) -> int:
    depth, i, quote = 0, open_idx, ""
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text) - 1


def process_css(css: str, scope: str) -> str:
    css = strip_comments(css)
    out: list[str] = []
    i, n = 0, len(css)
    while i < n:
        while i < n and css[i].isspace():
            i += 1
        if i >= n:
            break
        # Read prelude up to { or ; (quote & paren aware)
        start = i
        quote, paren = "", 0
        while i < n:
            ch = css[i]
            if quote:
                if ch == "\\":
                    i += 1
                elif ch == quote:
                    quote = ""
            elif ch in "\"'":
                quote = ch
            elif ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif ch == "{" and paren == 0:
                break
            elif ch == ";" and paren == 0:
                break
            i += 1
        prelude = css[start:i].strip()
        if i >= n:
            break
        if css[i] == ";":
            if prelude.startswith("@import") and "legacy" not in prelude:
                out.append(prelude + ";")
            i += 1
            continue
        # found {
        close = find_matching_brace(css, i)
        inner = css[i + 1 : close]
        i = close + 1
        low = prelude.lower()
        if low.startswith("@keyframes") or low.startswith("@-webkit-keyframes"):
            out.append(f"{prelude} {{{inner}}}")
            continue
        if low.startswith(("@font-face", "@page", "@property", "@counter-style")):
            out.append(f"{prelude} {{{inner}}}")
            continue
        if low.startswith(("@media", "@supports", "@layer", "@container", "@document")):
            nested = process_css(inner, scope)
            if nested.strip():
                out.append(f"{prelude} {{\n{nested}\n}}")
            continue
        sel = transform_selectors(prelude, scope)
        if not sel:
            continue
        out.append(f"{sel} {{{inner}}}")
    return "\n".join(out)


def add_base_global_rules(css: str) -> str:
    """Add a few non-scoped global rules that were previously on html/body."""
    return css


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    # 1) Studio shell: stays largely global (it is the outer chrome of the SPA).
    studio = (ROOT / "studio_frontend" / "styles.css").read_text(encoding="utf-8-sig")
    studio = strip_comments(studio)
    # Strip html/body and universal reset; theme.css owns the global reset.
    studio = re.sub(r"(?m)^html,\s*body\s*\{[^}]*\}\s*", "", studio, count=1)
    studio = re.sub(r"(?m)^\*\s*\{[^}]*\}\s*", "", studio, count=1)
    studio = studio.replace(":root {", ".studio-shell-root, :root {", 1)
    (OUT / "studio.css").write_text(
        "/* Generated from studio_frontend/styles.css (global SPA chrome). */\n" + studio.strip() + "\n",
        encoding="utf-8",
    )

    # 2) L1 deliberation layer scoped under .legacy-l1
    l1 = (ROOT / "deliberation_frontend" / "styles.css").read_text(encoding="utf-8-sig")
    (OUT / "l1.css").write_text(
        "/* Generated from deliberation_frontend/styles.css, scoped to .legacy-l1. */\n"
        + process_css(l1, ".legacy-l1")
        + "\n",
        encoding="utf-8",
    )

    # 3) L2 orchestrator/execution layer scoped under .legacy-l2
    l2 = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8-sig")
    (OUT / "l2.css").write_text(
        "/* Generated from frontend/styles.css, scoped to .legacy-l2. */\n"
        + process_css(l2, ".legacy-l2")
        + "\n",
        encoding="utf-8",
    )

    # 4) Architecture full-screen canvas scoped under .legacy-arch
    arch = (ROOT / "frontend" / "architecture.css").read_text(encoding="utf-8-sig")
    (OUT / "arch.css").write_text(
        "/* Generated from frontend/architecture.css, scoped to .legacy-arch. */\n"
        + process_css(arch, ".legacy-arch")
        + "\n",
        encoding="utf-8",
    )

    # 5) Screen wall inline CSS scoped under .legacy-screen
    screen_html = (ROOT / "frontend" / "screen.html").read_text(encoding="utf-8-sig")
    m = re.search(r"<style>(.*?)</style>", screen_html, flags=re.S)
    screen_css = m.group(1) if m else ""
    # Drop the embed-mode rules and html/body rules; scope the rest.
    screen_css = re.sub(r"html\.is-embed[^{}]*\{[^}]*\}", "", screen_css)
    screen_css = re.sub(r"(?m)^\s*html,\s*body\s*\{[^}]*\}", ".legacy-screen { background: radial-gradient(ellipse 76% 64% at 50% 36%, var(--bg-center) 0%, var(--bg-mid) 70%, var(--bg-edge) 100%); background-color: var(--bg-edge); color: var(--text); font-family: var(--font-sans); font-size: 13.5px; line-height: 1.6; }", screen_css, count=1)
    (OUT / "screen.css").write_text(
        "/* Generated from frontend/screen.html inline styles, scoped to .legacy-screen. */\n"
        + process_css(screen_css, ".legacy-screen")
        + "\n",
        encoding="utf-8",
    )

    for name in ("studio.css", "l1.css", "l2.css", "arch.css", "screen.css"):
        p = OUT / name
        print(name, len(p.read_text(encoding="utf-8").splitlines()), "lines")


if __name__ == "__main__":
    main()

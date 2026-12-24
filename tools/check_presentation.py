#!/usr/bin/env python3
"""表现层检查（L3 自有防线）：HTML 游戏包的玩家画面不得暴露内部实现。

判不合格（任一命中即 fail）：
1. 渲染/入口代码把资产路径当文字画给玩家（fillText/textContent/innerHTML
   同行出现 assets/ 路径，或「美术:」「音频:」路径清单式标签）。
2. 玩家可见字符串字面量含内部状态名（ST_*）——读 state.ST_* 属性不算，
   把它拼进画面文字才算。
3. index.html 可见文本含资产路径或 ST_* 内部名。
4. 美术资产未渲染：art_index 每件资产须有渲染落点——带 binds 的由核心
   反馈选出后 drawImage；无 binds 的差分图须在渲染代码里按 variant 选取；
   渲染代码里没有 drawImage 直接判不合格。
5. 音频路径不得画给玩家（同 1）；有音频资产时须有默认静音的播放开关
   （代码含 enabled=false 初始态或 muted），禁止自动播放裸奔。

用法: python tools/check_presentation.py <game_dir> [--json]
退出码: 0 通过 / 1 不合格 / 2 用法错误。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

RENDER_GLOBS = ("index.html", "src/main.js", "src/modules/renderer.js",
                "src/modules/audio_player.js", "styles.css")
VISIBLE_SINK = re.compile(r"fillText|textContent|innerHTML|innerText|document\.write")
ASSET_PATH = re.compile(r"assets/(art|audio)/")
PATH_LABEL = re.compile(r"(美术|音频|art|audio)\s*[:：]\s*['\"]?\s*\+")
STRING_LITERAL = re.compile(r"""(['"`])((?:\\.|(?!\1).)*)\1""")
INTERNAL_NAME = re.compile(r"\bST_[A-Z][A-Z0-9_]*\b")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def check_game(game_dir: Path) -> list[dict]:
    findings: list[dict] = []

    def fail(rule: str, where: str, detail: str) -> None:
        findings.append({"rule": rule, "where": where, "detail": detail})

    if not (game_dir / "index.html").is_file():
        fail("package", str(game_dir), "缺少 index.html，不是 HTML 游戏包")
        return findings

    sources: dict[str, str] = {}
    for rel in RENDER_GLOBS:
        text = _read(game_dir / rel)
        if text:
            sources[rel] = text
    # 兜底：src 下其它 js 也扫可见汇点，避免把路径清单藏进新模块。
    for path in sorted((game_dir / "src").rglob("*.js")) if (game_dir / "src").is_dir() else []:
        rel = path.relative_to(game_dir).as_posix()
        sources.setdefault(rel, _read(path))

    for rel, text in sources.items():
        for lineno, line in enumerate(text.splitlines(), 1):
            where = f"{rel}:{lineno}"
            if VISIBLE_SINK.search(line) and ASSET_PATH.search(line):
                fail("asset-path-visible", where, "资产路径被画进玩家画面")
            if PATH_LABEL.search(line) and ("fillText" in line or "textContent" in line):
                fail("asset-path-label", where, "资产路径清单式标签（美术:/音频:）")
            # 字符串字面量里的内部名：属性访问 state.ST_X 不在字面量内，不误杀。
            if rel.endswith((".js", ".html")):
                for _q, literal in STRING_LITERAL.findall(line):
                    if INTERNAL_NAME.search(literal) and VISIBLE_SINK.search(line):
                        fail("internal-name-visible", where,
                             f"内部状态名进入玩家可见文本: {literal[:60]}")

    html = sources.get("index.html", "")
    visible_html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    if ASSET_PATH.search(visible_html):
        fail("asset-path-visible", "index.html", "index.html 含资产路径文本")
    if INTERNAL_NAME.search(visible_html):
        fail("internal-name-visible", "index.html", "index.html 含 ST_* 内部名")

    # ---- 美术资产渲染落点 ----
    render_code = "\n".join(
        text for rel, text in sources.items() if rel.endswith(".js"))
    art_index_path = game_dir / "src/generated/art_index.json"
    art_items: list[dict] = []
    if art_index_path.is_file():
        try:
            art_items = json.loads(_read(art_index_path)).get("items", [])
        except (ValueError, AttributeError):
            fail("art-index", "src/generated/art_index.json", "美术索引 JSON 无效")
    svg_files = sorted((game_dir / "assets/art").rglob("*.svg")) \
        if (game_dir / "assets/art").is_dir() else []
    if (art_items or svg_files) and "drawImage" not in render_code:
        fail("art-not-rendered", "src/", "有美术资产但渲染代码从不 drawImage")
    for item in art_items:
        file_rel = str(item.get("file", "")).removeprefix("game/")
        if file_rel and not (game_dir / file_rel).is_file():
            fail("art-missing", file_rel, "索引引用的美术文件不存在")
            continue
        variant = str(item.get("variant", ""))
        if item.get("binds"):
            # 带 binds：核心反馈选出，渲染须消费 feedback.art。
            if "feedback.art" not in render_code and "getFeedback" not in render_code:
                fail("art-not-rendered", file_rel,
                     f"带 binds 的美术 {variant} 无反馈渲染落点")
        elif variant:
            # 无 binds 差分图：渲染代码须按 variant（或其角色前缀）选取。
            prefix = variant.rsplit("_", 1)[0]
            if variant not in render_code and prefix not in render_code:
                fail("art-not-rendered", file_rel,
                     f"无 binds 美术 {variant} 未被渲染代码按 variant 选取")

    # ---- 音频：默认静音开关 ----
    audio_files = sorted((game_dir / "assets/audio").rglob("*.wav")) \
        if (game_dir / "assets/audio").is_dir() else []
    if audio_files:
        has_player = "new Audio" in render_code or "AudioCtor" in render_code \
            or "createAudioPlayer" in render_code
        default_muted = bool(re.search(
            r"enabled\s*=\s*false|muted\s*=\s*true|声音：关", render_code + html))
        if has_player and not default_muted:
            fail("audio-not-muted-default", "src/",
                 "有音频播放但未见默认静音初始态")
        if not has_player:
            fail("audio-not-played", "src/",
                 "有音频资产但无播放代码（路径也不许画给玩家，须接播放或移除资产）")

    return findings


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if a != "--json"]
    if len(args) != 1:
        print(__doc__)
        return 2
    game_dir = Path(args[0]).resolve()
    findings = check_game(game_dir)
    if "--json" in argv:
        print(json.dumps({"game": str(game_dir), "passed": not findings,
                          "findings": findings}, ensure_ascii=False, indent=2))
    elif findings:
        print(f"表现层检查不合格（{len(findings)} 项）: {game_dir}")
        for f in findings:
            print(f"  [{f['rule']}] {f['where']} — {f['detail']}")
    else:
        print(f"表现层检查通过: {game_dir}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

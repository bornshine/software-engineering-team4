from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict

from .schemas import SessionState

TEMPLATE_REPLAY_PATH = Path(__file__).resolve().parent / "verifier" / "templates" / "scenario_replay.mjs"
AUTHORITATIVE_REPLAY_CMD = "npm run replay -- {scenario_file}"


def inject_authoritative_replay_harness(main_ws: Path, session: SessionState) -> Path:
    """
    §4.2 权威回放器注入：
    TECH 合并后确定性写入 game/tools/scenario_replay.mjs 并锁定 package.json 的 replay 脚本，
    防止模型自由发挥导致 scenario/v1 动作词表方言不一致。
    """
    game_dir = main_ws / "game"
    tools_dir = game_dir / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    target = tools_dir / "scenario_replay.mjs"
    shutil.copyfile(TEMPLATE_REPLAY_PATH, target)

    pkg_path = game_dir / "package.json"
    pkg: Dict[str, Any] = {}
    if pkg_path.exists():
        try:
            loaded = json.loads(pkg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                pkg = loaded
        except Exception:
            pkg = {}
    pkg.setdefault("name", session.project_id)
    pkg.setdefault("version", "0.1.0")
    pkg.setdefault("private", True)
    scripts = pkg.get("scripts")
    if not isinstance(scripts, dict):
        scripts = {}
    scripts["replay"] = "node tools/scenario_replay.mjs"
    pkg["scripts"] = scripts
    pkg_path.write_text(json.dumps(pkg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    session.tech_profile.runtime_harness["scenario_replay"] = AUTHORITATIVE_REPLAY_CMD
    return target

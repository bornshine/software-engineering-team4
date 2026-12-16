"""Authoritative scenario/v1 replay harness injector (Option 4A).

After TECH-001 (BOOTSTRAP group) is activated on main, L2 deterministically injects
the authoritative `scenario_replay.mjs` template into `game/tools/scenario_replay.mjs`,
pins `game/package.json` `scripts.replay`, and normalizes `tech_profile.runtime_harness`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

from se_contracts.schemas import SessionState
from se_contracts.state_owner import atomic_write_text

TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "se_contracts" / "templates" / "scenario_replay.mjs"
HARNESS_REL_PATH = "game/tools/scenario_replay.mjs"
CANONICAL_REPLAY_CMD = "npm run replay -- {scenario_file}"


def inject_authoritative_replay_harness(session: SessionState, workspace: Path) -> List[str]:
    """Delegate harness injection to the active GameEnginePlugin (falls back to built-in Node replay harness)."""
    engine_plugin_id = (
        getattr(session.tech_profile, "engine_plugin_id", None)
        if session.tech_profile is not None
        else None
    )
    if engine_plugin_id:
        try:
            from engine_plugins.registry import get_engine_plugin_registry

            plugin = get_engine_plugin_registry().resolve(engine_plugin_id)
            return plugin.inject_harness(session, workspace)
        except Exception:
            pass

    modified: List[str] = []
    if not TEMPLATE_PATH.is_file():
        return modified

    target_harness = workspace / HARNESS_REL_PATH
    target_harness.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target_harness, TEMPLATE_PATH.read_text(encoding="utf-8"))
    modified.append(HARNESS_REL_PATH)

    pkg_path = workspace / "game" / "package.json"
    pkg: dict = {}
    if pkg_path.is_file():
        try:
            loaded = json.loads(pkg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                pkg = loaded
        except Exception:
            pkg = {}
    pkg.setdefault("name", session.project_id)
    pkg.setdefault("version", "0.1.0")
    pkg.setdefault("private", True)
    scripts = dict(pkg.get("scripts") or {})
    scripts["replay"] = "node tools/scenario_replay.mjs"
    pkg["scripts"] = scripts
    pkg_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(pkg_path, json.dumps(pkg, ensure_ascii=False, indent=2) + "\n")
    modified.append("game/package.json")

    if session.tech_profile is not None:
        harness_cfg = dict(session.tech_profile.runtime_harness or {})
        harness_cfg["scenario_replay"] = CANONICAL_REPLAY_CMD
        session.tech_profile.runtime_harness = harness_cfg
    return modified

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    repo_root: Path
    data_dir: Path
    db_path: Path
    specs_dir: Path
    sandboxes_dir: Path
    workspaces_dir: Path
    history_dir: Path
    model_pool_path: Path
    external_engine_plugins_dir: Path
    extra_engine_plugin_dirs: tuple[Path, ...]
    frontend_dist_dir: Path
    contract_path: Path
    llm_max_concurrency: int
    reasoning_char_cap: int
    llm_request_timeout_sec: float = 600.0

    @classmethod
    def from_env(cls) -> "Settings":
        root = _repo_root()
        data_dir = Path(os.environ.get("WORKBENCH_DATA_DIR", str(root / ".data"))).resolve()
        default_pool = Path.home() / ".gamecraft_workbench" / "model_pool.json"
        model_pool_path = Path(
            os.environ.get("WORKBENCH_MODEL_POOL_PATH", str(default_pool))
        ).resolve()
        external_dir = Path(
            os.environ.get("WORKBENCH_EXTERNAL_PLUGINS_DIR", str(root / "plugins" / "engines"))
        ).resolve()
        extra_raw = os.environ.get("WORKBENCH_ENGINE_PLUGIN_DIRS", "").strip()
        extra_dirs: list[Path] = []
        if extra_raw:
            for item in extra_raw.split(os.pathsep):
                item = item.strip()
                if item:
                    extra_dirs.append(Path(item).resolve())
        frontend_dist = Path(
            os.environ.get("WORKBENCH_FRONTEND_DIST", str(root / "frontend_v2" / "dist"))
        ).resolve()
        return cls(
            repo_root=root,
            data_dir=data_dir,
            db_path=data_dir / "app.db",
            specs_dir=data_dir / "specs",
            sandboxes_dir=data_dir / "sandboxes",
            workspaces_dir=data_dir / "workspaces",
            history_dir=data_dir / "history",
            model_pool_path=model_pool_path,
            external_engine_plugins_dir=external_dir,
            extra_engine_plugin_dirs=tuple(extra_dirs),
            frontend_dist_dir=frontend_dist,
            contract_path=root / "contracts" / "api_contract.json",
            llm_max_concurrency=max(1, int(os.environ.get("WORKBENCH_LLM_MAX_CONCURRENCY", "4"))),
            reasoning_char_cap=max(2000, int(os.environ.get("WORKBENCH_REASONING_CHAR_CAP", "36000"))),
            llm_request_timeout_sec=max(5.0, float(os.environ.get("WORKBENCH_LLM_REQUEST_TIMEOUT_SEC", "600"))),
        )

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.specs_dir,
            self.sandboxes_dir,
            self.workspaces_dir,
            self.history_dir,
            self.external_engine_plugins_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from app.models.engine import (
    AssetPluginInfo,
    BuildVerifyResult,
    EngineManifest,
    EnvDetectionResult,
    PreviewInfo,
)


class GameEnginePlugin(ABC):
    """Pluggable game engine contract (PRODUCT_PLAN Chapter 6.1, 6 methods)."""

    @abstractmethod
    def manifest(self) -> EngineManifest:
        """Return plugin identity, platform, language, renderer, supported assets, and MCP flag."""

    @abstractmethod
    def detect_environment(self) -> EnvDetectionResult:
        """Probe local engine CLI, headless browser, and user-managed MCP status honestly."""

    @abstractmethod
    def scaffold_project(self, workspace: Path, profile: dict[str, Any]) -> list[str]:
        """0-token deterministic project scaffold creating runtime shell and asset manifest."""

    @abstractmethod
    def get_write_scopes(self, kind: str, req_id: str, module_id: str) -> list[str]:
        """Return deterministic, non-overlapping exclusive write-scope paths for a discipline."""

    @abstractmethod
    def verify_build_and_replay(
        self, workspace: Path, scenarios: list[dict[str, Any]]
    ) -> BuildVerifyResult:
        """Run static syntax/asset closure checks and real headless build/runtime verification."""

    @abstractmethod
    def prepare_preview(self, workspace: Path, project_id: str = "") -> PreviewInfo:
        """Prepare playable preview metadata and cache-busting preview key for the workbench."""

    def platform_managed_paths(self) -> list[str]:
        """Return relative POSIX paths managed by the engine scaffold (exempt from scope conflicts)."""
        return []


class AssetProviderPlugin(ABC):
    """Pluggable asset provider/validator contract (SVG vector, WAV synth, reserved image slot)."""

    @abstractmethod
    def info(self) -> AssetPluginInfo:
        """Return plugin metadata and enabled state."""

    @abstractmethod
    def validate_asset(self, path: Path) -> tuple[bool, list[str]]:
        """Validate an asset file on disk, returning (ok, error_messages)."""

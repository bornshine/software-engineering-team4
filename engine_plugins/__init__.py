"""Extensible Game Engine Plugin Module for RJGC-Agent.

Provides:
- `GameEnginePlugin` ABC & Pydantic contracts (`EnginePluginManifest`, `EngineCapabilities`,
  `EngineEnvironmentStatus`, `DeliberationGuidance`)
- `EnginePluginRegistry` with directory auto-discovery (`plugins/engines/*`), Python entry_points
  support, isolated error reporting, hot-reload, and plugin scaffolding
- Built-in reference plugin `WebCanvasTsPlugin` (`web-canvas-ts`)
"""

from .builtin.web_canvas_ts.plugin import WebCanvasTsPlugin
from .contracts import (
    PLUGIN_ID_RE,
    DeliberationGuidance,
    EngineCapabilities,
    EngineEnvironmentStatus,
    EnginePluginManifest,
    GameEnginePlugin,
    PluginValidationError,
)
from .registry import (
    DEFAULT_ENGINE_PLUGIN_ID,
    ENTRY_POINT_GROUP,
    EnginePluginRegistry,
    RegisteredEnginePlugin,
    get_engine_plugin_registry,
)

__all__ = [
    "DEFAULT_ENGINE_PLUGIN_ID",
    "ENTRY_POINT_GROUP",
    "PLUGIN_ID_RE",
    "DeliberationGuidance",
    "EngineCapabilities",
    "EngineEnvironmentStatus",
    "EnginePluginManifest",
    "EnginePluginRegistry",
    "GameEnginePlugin",
    "PluginValidationError",
    "RegisteredEnginePlugin",
    "WebCanvasTsPlugin",
    "get_engine_plugin_registry",
]

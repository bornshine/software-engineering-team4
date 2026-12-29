from __future__ import annotations

from app.plugins.base import AssetProviderPlugin, GameEnginePlugin
from app.plugins.godot4_plugin import Godot4Plugin
from app.plugins.html5_plugin import Html5CanvasPlugin
from app.plugins.registry import PluginRegistry
from app.plugins.svg_asset import (
    ReservedImageGenSlot,
    SvgAssetProvider,
    WavSynthAssetProvider,
)

__all__ = [
    "AssetProviderPlugin",
    "GameEnginePlugin",
    "Godot4Plugin",
    "Html5CanvasPlugin",
    "PluginRegistry",
    "ReservedImageGenSlot",
    "SvgAssetProvider",
    "WavSynthAssetProvider",
]

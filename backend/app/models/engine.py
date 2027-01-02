from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class EngineManifest(BaseModel):
    plugin_id: str
    display_name: str
    platform: str
    language: str
    renderer: str
    supported_assets: list[str]
    requires_mcp: bool = False
    source: Literal["builtin", "local_external", "env_external"] = "builtin"
    description: str = ""
    # Thin engine code-convention contract (owned by the plugin, not the LLM):
    # tells L2/L3 how program modules must be authored/loaded for this engine.
    module_format: Literal["classic_global", "esm", "gdscript", "custom"] = "custom"
    entry_script: str = ""
    asset_loader_script: str = ""
    code_convention: str = ""

    def program_code_convention_text(self) -> str:
        """Compact per-engine code contract injected into program task prompts."""
        if self.code_convention.strip():
            return self.code_convention.strip()
        if self.module_format == "classic_global":
            entry = self.entry_script or "runtime/engine_loop.js"
            loader = self.asset_loader_script or "runtime/asset_loader.js"
            return (
                "引擎插件约定 classic_global（经典脚本 + 动态模块注册）："
                "禁止任何顶层 import/export 语法（模块脚本不是 ES Module）；"
                "每个程序模块必须用 IIFE 包裹，并在文件末尾调用 "
                "window.GAMECRAFT_REGISTER_MODULE({ module_id: '<module_id>', "
                "init: function(game){...}, update: function(dt, game){...}, "
                "render: function(game){...}, handleInput: function(action, payload, game){...}, "
                "reset: function(game){...}, snapshot: function(game){...} "
                "}) 注册到运行时；模块必须实现 init/update/render 并在 render 中通过 game.ctx/game.canvas "
                "绘制实际玩法画面（禁止只显示默认底座），可通过 game.shared 共享跨模块状态、"
                "game.setHud(scoreText, statusText)/game.setScore(n) 更新 HUD，保留模块内常量表；"
                "基础运行时会用模块的 reset/update/handleInput/snapshot 自动生成运行验收门面，"
                "因此 reset 应恢复真实初始状态，snapshot 应返回当前真实状态且覆盖冻结验收场景使用的字段路径，"
                "handleInput 应接受这些场景中的 action 并复用实际玩法函数；"
                "玩家可见文案必须通过运行时 game.readInteractionCopy('<冻结键>') 读取，"
                "或使用 window.readInteractionCopy('<冻结键>')，禁止把内部键名、模块 ID 或内部状态标识直接显示在 HUD/画布上；"
                "每个模块还必须在注册对象顶层声明 inputBindings，把真实键盘/鼠标输入映射到 handleInput 的语义动作，"
                "例如 inputBindings: { keyboard: { KeyA: 'move_left', ArrowLeft: 'move_left', Enter: 'start_run', Space: 'attack' }, "
                "pointer: { pointerdown: 'shoot', pointermove: 'aim', pointerup: 'release_shoot', click: 'confirm', wheel: 'zoom' } }，"
                "或数组 [{ device: 'keyboard', event: 'keydown', code: 'KeyD', action: 'move_right' }, "
                "{ device: 'pointer', event: 'pointerdown', button: 0, action: 'shoot' }]；"
                "真实键鼠事件会由运行时光桥接到同一套 handleInput 语义动作，玩家操作必须真正改变玩法状态；"
                "禁止只支持验收 facade.act() 而无法用真实键鼠操作，也禁止只轮询 game.keys/pointer 而不实现 inputBindings+handleInput；"
                "必须把 asset_manifest.json 登记的全部图像/SVG 实物资产真正接入玩法画面：程序模块的 init（可为 async）须通过 "
                "game.assets.getImage('<asset_id>') 预加载所有已登记图像资产（可用 game.assets.listIds()/getEntry() 识别图像类资产），"
                "render 中须用 game.ctx.drawImage(已加载图像, ...) 绘制角色、场景、目标圈、特效、道具、界面等对应的真实实物；"
                "不得仅用 fillRect/arc/路径等几何图元重画替代已提供的角色或场景实物，不得直接写未登记的图片路径绕过 asset_id，"
                "也不得只加载不绘制；画廊实物与试玩画布必须使用同一批登记资产；"
                "index.html 用普通 <script src=\"...\"> 按顺序加载模块，禁止 type=\"module\"；"
                f"运行入口为 {entry}；资源通过 {loader} 的 asset_id 间接加载。"
            )
        if self.module_format == "esm":
            entry = self.entry_script or "index.html"
            return (
                "引擎插件约定 esm（ES Module）：模块脚本使用 export/import 语法，"
                "index.html 中模块脚本必须以 <script type=\"module\" src=\"...\"> 加载，"
                f"入口为 {entry}；资源通过 asset_id 间接加载。"
            )
        if self.module_format == "gdscript":
            return (
                "引擎插件约定 gdscript（Godot 4）：程序模块使用 GDScript 与 Godot 节点/场景约定，"
                "禁止输出 Web/JS 语法；资源通过 asset_id 与引擎资源加载约定间接引用。"
            )
        return ""


class EnvDetectionResult(BaseModel):
    plugin_id: str
    ready: bool
    cli_found: bool
    cli_path: str = ""
    cli_version: str = ""
    headless_browser_found: bool = False
    headless_browser_path: str = ""
    mcp_required: bool = False
    mcp_connected: bool = False
    mcp_note: str = ""
    issues: list[str] = Field(default_factory=list)


class AssetPluginInfo(BaseModel):
    plugin_id: str
    display_name: str
    kind: Literal["svg_vector", "wav_synth", "image_gen_slot"]
    enabled: bool
    description: str


class EngineCatalogItem(BaseModel):
    manifest: EngineManifest
    detection: EnvDetectionResult


class EngineListResponse(BaseModel):
    engines: list[EngineCatalogItem]
    asset_plugins: list[AssetPluginInfo]


class EngineScaffoldRequest(BaseModel):
    plugin_id: str = Field(..., pattern=r"^[a-z][a-z0-9_-]{1,40}$")
    display_name: str = Field(..., min_length=1, max_length=80)
    language: str = "JavaScript"
    platform: str = "Web"


class EngineScaffoldResponse(BaseModel):
    plugin_id: str
    plugin_dir: str
    files_created: list[str]
    engines: list[EngineCatalogItem]


class BuildVerifyCheck(BaseModel):
    name: str
    passed: bool
    detail: str


class BuildVerifyResult(BaseModel):
    plugin_id: str
    passed: bool
    mode: Literal["real_headless", "static_only", "fail_closed"]
    checks: list[BuildVerifyCheck] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PreviewInfo(BaseModel):
    ready: bool
    entry_rel_path: str = ""
    preview_url: str = ""
    preview_key: str = ""
    note: str = ""

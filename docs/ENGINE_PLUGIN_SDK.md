# 游戏引擎插件开发指南（Engine Plugin SDK）

本项目通过 `engine_plugins/` 模块将「具体使用什么游戏引擎制作」从核心三层架构（L1 策划 / L2 编排 / L3 执行）中完全解耦。
任何团队成员或第三方开发者都可以为一个具体游戏引擎（如 **Godot 4、Unity、Unreal Engine、Cocos Creator、Phaser、PyGame、RPG Maker** 等）编写独立插件并热插拔接入工作台，无需修改核心代码。

---

## 1. 插件目录与发现机制

插件注册中心（`engine_plugins.EnginePluginRegistry`）按以下顺序自动发现插件：

1. **内置参考插件**：`engine_plugins/builtin/web_canvas_ts/`（默认 `web-canvas-ts`）
2. **外部本地插件目录**：`plugins/engines/<your-plugin-id>/`（推荐！任何不以 `_` 或 `.` 开头的子目录）
3. **环境变量扩展目录**：`SE_ENGINE_PLUGIN_DIRS`（支持多个路径，Windows 用 `;` 分隔，Linux/macOS 用 `:` 分隔）
4. **Python 包入口点**：在 `pyproject.toml` 中声明 `[project.entry-points."rjgc.engine_plugins"]`

> **快速起步**：可以在工作台顶部「**引擎插件**」面板点击「**+ 生成新插件脚手架**」，或直接复制 `plugins/engines/_template/` 为 `plugins/engines/<your-engine>/`。
>
> **仓库已内置两个执行层插件**（默认停用，在工作台「引擎插件」面板点击「启用并选用」即可开启）：
> - `plugins/engines/godot4-2d/`：Godot 4（2D / GDScript），**通过用户自行安装的 Godot AI MCP 插件（`addons/godot_ai`）控制 Godot 编辑器**；同时提供 Godot 工程骨架、无头回放/验收脚本与本机 Godot 4 CLI 探测；
> - `plugins/engines/html5-web/`：HTML5 Web（Canvas 2D / Vanilla JS，零构建），注入 `index.html`、`src/main.js`、`tools/serve.mjs` 与 Node 无头回放/构建脚本。
>
> **启用即自动选型**：在插件面板启用任一插件（或一键脚手架生成插件）后，系统会自动把它设为当前技术栈（`default_plugin_id`）。之后从第一层送入第二层、且未显式指定 `preferred_engine_plugin` 的项目，会自动按该技术栈生成 `TechProfile`、工程骨架与回放/验收脚本并开始制作。若同时启用多个插件，最近启用的插件生效；可在面板点击「设为当前技术栈」随时切换。停用当前插件时会自动回退到最近启用的其余外部插件，没有则回退到内置 `web-canvas-ts`。
>
> **Godot 插件必须走 Godot AI MCP**：Godot 插件是本系统控制 Godot 软件的工具，**必须经用户自行安装并启用的 Godot AI MCP 插件才能操作 Godot 编辑器**；没有 MCP 就无法操作。本平台**不会替用户安装、启用或配置 MCP**，未安装或未连接编辑器时会在面板如实标记并返回明确错误码（如 `MCP_NOT_INSTALLED` / `MCP_EDITOR_NOT_CONNECTED`）。

---

## 2. 插件目录结构

```text
plugins/engines/godot4-2d/
├── plugin.yaml     # 插件元数据声明（必需）
├── plugin.py       # 继承 GameEnginePlugin 的插件类（必需）
├── mcp_client.py   # Godot AI MCP 客户端（streamable HTTP，发现能力文件/鉴权/工具调用）
├── mcp_bridge.py   # 供本系统调用的 MCP 控制桥 CLI
└── README.md       # 使用说明（推荐）
```

### `plugin.yaml` 必填字段

```yaml
schema_version: engine_plugin/v1
plugin_id: godot4-2d                  # 唯一 ID：小写字母/数字/连字符/下划线 (2~64 字符)
name: Godot 4 (2D / GDScript)
version: 0.1.0
engine_family: godot                  # godot | unity | unreal | cocos | web | custom
description: 使用 Godot 4 与 GDScript 制作 2D 独立游戏
author: your-name
entry_point: plugin.py:Godot4Plugin   # 文件路径:类名
supported_scope_tiers:
  - micro_2d
  - indie_stylized_2d
default_platform: desktop
default_language: gdscript
default_render: godot_2d_forward_plus
data_format: yaml
capabilities:
  dimensions: ["2d"]
  headless_replay: true
  auto_build: true
  auto_test: true
  asset_formats: ["png", "svg"]
  audio_formats: ["wav", "ogg"]
  script_extensions: [".gd", ".tscn"]
```

---

## 3. 核心接口 `GameEnginePlugin`

所有插件必须继承 `engine_plugins.contracts.GameEnginePlugin`：

| 方法 | 作用阶段 | 是否必填 | 说明 |
| --- | --- | --- | --- |
| `manifest()` | 全局注册 | **必填** | 返回 `EnginePluginManifest`（`plugin_id` 必须与 `plugin.yaml` 一致） |
| `build_tech_profile(bundle, engine_config=None)` | L2 · B-1 / G1 | **必填** | 根据第一层交接包生成该引擎专属的 `TechProfile`（平台、语言、渲染、目录结构与构建/测试命令） |
| `detect_environment()` | 工作台自检 | 可选 | 探测本机是否安装该引擎 CLI（如 `godot --version` / `Unity -batchmode`） |
| `get_deliberation_guidance(scope_tier)` | L1 · 策划期 | 可选 | 提供该引擎的美术/音频格式与边界提示（严禁向策划表注入具体实现代码） |
| `get_task_writable_paths(kind, req_id, gdd_ref)` | L2/L3 · 写域 | 可选 | 覆盖各工种的写域白名单；返回 `None` 则沿用标准 `game/` 目录 |
| `inject_harness(session, workspace)` | L2 · TECH-001 后 | 可选 | 在基础工程激活后向工作区注入引擎工程配置或无头回放测试脚本 |
| `get_execution_prompt_addon(task_kind, tech_profile)` | L3 · AI 生产 | 可选 | 向第三层生产/审校 Agent 注入引擎专属代码与资产规范说明 |
| `validate_artifact_files(task_kind, files, workspace)` | L2/L3 · 校验 | 可选 | 返回静态校验错误列表；空列表表示通过 |

---

## 4. 热加载与错误隔离

- 在开发或放入新插件后，**无需重启服务**，在工作台点击「**引擎插件 → ↻ 刷新扫描插件**」（或调用 `POST /api/studio/engine-plugins/reload`）即可热加载。
- 损坏的插件（语法错误、manifest 字段非法、ID 冲突等）会被自动隔离并在 UI 的「加载异常」区域给出明确报错，绝不会拖垮主工作台。

---

## 5. 开发验证建议

编写完插件后，建议至少验证以下 4 项：
1. `EnginePluginRegistry().reload()` 无 `load_errors`；外部插件默认停用，调用 `registry.set_enabled("<your-plugin-id>", True)` 启用后可通过 `registry.get("<your-plugin-id>")` 获取，且 `registry.default_plugin_id` 自动切到该插件；
2. `detect_environment()` 在未安装与已安装引擎工具链时均能稳定返回而不抛异常；
3. `build_tech_profile(bundle)` 返回合法 `TechProfile` 且 `engine_plugin_id == "<your-plugin-id>"`；
4. 在工作台 L2 G1 门禁中选择你的插件，确认 `TechProfile` 正确写入 `contracts/tech_profile.yaml` 并传递到 L3 执行层。
5. 若插件实现了 `inject_harness()` / `validate_artifact_files()`，可单独调用验证幂等性与静态校验结果（不改动 L2/L3 核心代码）。

## 6. 执行层（L3）如何消费插件

- `TechProfile` 由 `propose_tech_profile()` 调用插件 `build_tech_profile()` 生成，并随交接包、G1 确认写入 `contracts/tech_profile.yaml`；
- L3 的 AI 生产者与验收者按 `tech_profile.engine_plugin_id` 调用 `get_execution_prompt_addon()` 注入引擎规范；
- L2 E8 技术接收在 BOOTSTRAP 阶段调用 `inject_harness()`（幂等）注入引擎工程骨架与权威回放脚本；
- 插件机制不改动 L2/L3 编排与执行核心代码，所有引擎差异均收敛在 `plugins/engines/<id>/` 内。

## 7. 与 Godot AI MCP 插件的边界（产品约束）

- **必须经 MCP 控制 Godot**：Godot 插件的控制能力（启动编辑器打开项目、查询编辑器状态、创建/修改脚本、打开/保存场景、增改节点、运行/停止游戏、截图、读日志、跑测试等）全部通过 **Godot AI MCP**（`addons/godot_ai` 插件自动启动的 streamable HTTP MCP 服务，默认 `127.0.0.1:<port>/mcp`）实现；没有 MCP 即不能操作 Godot；
- **不是 MCP 安装器**：插件不会下载、安装、启用或配置任何 MCP 插件 / MCP 服务器（包括 `godot_ai`、`godot-mcp` 等），也不会修改用户项目里的 `project.godot`/`addons/` 或本机 MCP 客户端配置；
- **如实反映「用户没装 / 未连接」**：`EngineEnvironmentStatus` 提供 `integration_mode`、`mcp_required`、`mcp_installed`、`mcp_server_running`、`mcp_editor_connected`、`mcp_sessions`、`mcp_endpoint`、`mcp_note`。Godot 插件探测本机 Godot 引擎（PATH、`GODOT_BIN`、注册表、常见安装目录、磁盘根目录便携版）、Godot AI MCP 能力文件、MCP 服务可达性与已连接的 Godot 编辑器会话；任一环节缺失都会在面板如实提示，且控制调用抛出稳定错误码；
- **控制通道**：`Godot4Plugin` 提供 `mcp_status()`、`mcp_list_sessions()`、`mcp_call(tool, args)`、`launch_editor(project_dir)` 以及脚本/场景/运行/测试等便捷方法；`plugins/engines/godot4-2d/mcp_bridge.py` 提供等价的命令行工具入口，供本系统其他进程直接调用；
- **无头脚本定位**：`runtime_harness` 中的 Godot CLI 无头命令（`--headless --no-header`）仅用于 L1/L2 离线确定性验收（stdout 为纯净 JSON）；它是自动检查工具，不替代 Godot AI MCP 对 Godot 编辑器的控制。

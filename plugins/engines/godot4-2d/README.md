# Godot 4 (2D / GDScript · Godot AI MCP) 执行层引擎插件（`godot4-2d`）

本插件是本系统控制 Godot 软件的工具，同时为执行层提供 Godot 4 技术栈（工程骨架、无头验收脚本与 AI 规范）。

## 核心原则：必须经 Godot AI MCP 控制 Godot

- **控制 Godot 编辑器必须走 Godot AI MCP**：由用户自行在 Godot 项目中安装并启用 **Godot AI** 插件（`addons/godot_ai`，MCP 服务默认 `http://127.0.0.1:<port>/mcp`），本插件作为 MCP 客户端控制 Godot。**没有安装/启用 MCP 就无法操作 Godot**，插件会明确报错（`MCP_NOT_INSTALLED` / `MCP_NOT_ENABLED` / `MCP_EDITOR_NOT_CONNECTED` 等）。
- **本插件不是 MCP 安装器**：不会下载、安装、启用或配置任何 MCP 插件或 MCP 服务器，也不会修改用户项目的 `addons/`、`project.godot` 或本机 MCP 客户端配置。
- **如实反映状态**：工作台插件面板分别显示 Godot 4 引擎（路径/版本）与 Godot AI MCP 状态：
  - `未安装 / 未检测到`（无法控制 Godot，不会代为安装）
  - `已安装但 MCP 服务未运行`
  - `MCP 服务运行中，但未连接 Godot 编辑器`
  - `已连接 N 个 Godot 编辑器会话`

## MCP 控制能力

`plugin.py` 中的 `Godot4Plugin` 提供：

- `mcp_status(project_dir=None)`：引擎 + MCP + 项目 addon 状态；
- `mcp_list_sessions()` / `activate_session(hint)` / `get_editor_state()`；
- `mcp_call(tool_name, arguments)`：调用任意 Godot AI MCP 工具；
- `create_script` / `patch_script` / `read_script`、`open_scene` / `save_scene` / `get_scene_hierarchy`、`create_node` / `set_node_property`、`run_project` / `stop_project`、`screenshot` / `read_logs` / `run_tests` / `quit_editor`；
- `launch_editor(project_dir, wait_seconds=60)`：仅当项目已安装并启用 `addons/godot_ai` 时启动 Godot 编辑器并等待 MCP 会话就绪；否则拒绝并提示用户自行安装/启用 MCP。

命令行控制桥（等价能力，供本系统其他进程/Agent 直接调用）：

```bash
# 查看引擎与 MCP 状态（--project 可附加检查某个 Godot 项目是否安装并启用 Godot AI 插件）
python plugins/engines/godot4-2d/mcp_bridge.py status --project <godot_project_dir>

# 列出已连接的 Godot 编辑器会话
python plugins/engines/godot4-2d/mcp_bridge.py sessions

# 仅当项目已安装并启用 MCP 时启动 Godot 编辑器并等待会话
python plugins/engines/godot4-2d/mcp_bridge.py launch --project <godot_project_dir> --wait 60

# 调用任意 Godot AI MCP 工具
python plugins/engines/godot4-2d/mcp_bridge.py call editor_state
python plugins/engines/godot4-2d/mcp_bridge.py call script_create --args-file args.json
```

## 本机 Godot 引擎探测

自动探测 Godot 4 CLI（结果缓存 5 秒，点击「刷新扫描插件」可立即重扫）：

1. 环境变量 `GODOT_BIN` / `GODOT4_BIN` / `GODOT_EXECUTABLE`（文件或所在目录均可，优先级最高）；
2. `PATH` 中的 `godot4` / `godot` 等命令；
3. Windows 注册表 App Paths 与文件关联；
4. 常见安装目录（Program Files、LocalAppData、Downloads、Desktop、scoop、choco、Steam 等）；
5. Windows 各固定磁盘根目录浅层扫描（支持 `D:\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64.exe` 这类便携解压形态）。

多版本并存时选择版本号最高的 Godot 4.x 稳定版；Windows 下无头验收命令优先使用 `*_console.exe`，启动编辑器 GUI 时自动切回普通 exe。

## 执行层钩子

- 生成 `TechProfile`：`language=gdscript`、`render=godot_2d`、`data_format=json`；`runtime_harness` 提供 `--headless --no-header` 的构建/单测/场景回放/性能/存读档/预览命令（仅作 L1/L2 离线确定性验收）；
- `inject_harness()` 生成最小可运行 Godot 工程骨架（`game/project.godot`、`game/scenes/main.tscn`、`game/src/main.gd`）与 `game/tools/*.gd` 验收脚本；不写入任何 MCP 插件/autoload；
- 向执行层 AI 提示注入 GDScript 规范与「控制器必须经 Godot AI MCP」约束；
- 对 `.gd` / `.tscn` / `.json` / `.godot` 产物提供静态校验。

## 启用与自动选型

在工作台「引擎插件」面板点击「启用并选用」（或 `POST /api/studio/engine-plugins/configure`，`{"action":"set_enabled","plugin_id":"godot4-2d","enabled":true}`）后，系统会自动将该插件设为当前技术栈；后续未显式指定引擎的项目会直接采用 Godot 4 技术栈开始制作。

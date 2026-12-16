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

---

## 2. 插件目录结构

```text
plugins/engines/godot4-2d/
├── plugin.yaml     # 插件元数据声明（必需）
├── plugin.py       # 继承 GameEnginePlugin 的插件类（必需）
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
1. `EnginePluginRegistry().reload()` 无 `load_errors` 且能通过 `registry.get("<your-plugin-id>")` 获取；
2. `detect_environment()` 在未安装与已安装引擎工具链时均能稳定返回而不抛异常；
3. `build_tech_profile(bundle)` 返回合法 `TechProfile` 且 `engine_plugin_id == "<your-plugin-id>"`；
4. 在工作台 L2 G1 门禁中选择你的插件，确认 `TechProfile` 正确写入 `contracts/tech_profile.yaml` 并传递到 L3 执行层。

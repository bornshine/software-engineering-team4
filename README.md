# 多智能体游戏生成系统（软件工程实践第四组 · `1.0.0`）

> 输入一个游戏想法，经 **策划讨论（L1）→ 编排控制（L2）→ 执行产出（L3）** 三层多智能体协作，自动产出一个**人能直接上手游玩、通过真实引擎入口验收**的 **HTML5 / Godot 4** 游戏。

[![Tag](https://img.shields.io/badge/release-1.0.0-brightgreen)](https://github.com/bornshine/software-engineering-team4/releases/tag/1.0.0)
[![L0 Gate](https://img.shields.io/badge/L0%20gate-143%2F143%20PASS-success)](#测试与质量门禁)

> [!TIP]
> **新同学 / 评委 5 分钟速览**：请直接从 **[`herme/`](herme/README.md)** 开始阅读（项目现状、团队分工、目录说明、演示指南）；已通过真实 API 跑通的游戏成品统一归档在 **[`release/`](release/README.md)**；AI 与开发者的完整工程规矩见 **[`AGENTS.md`](AGENTS.md)**。

---

## 一、核心理念与已实证里程碑

**核心原则**：机制跑通、Mock 全绿、单测全绿都不算完成——**真 API 生产、独立双盲 QA 通过、真实浏览器/无头引擎入口跑到结局（`playing → won`）**，才算 `RELEASED`。

| 里程碑 | 基线 | 状态与证据 | 成品位置 |
|---|---|---|---|
| **HTML5 全链路真实 API `RELEASED`** | `new-SE@8814cdf` (2026-12-21) | 6/6 组真 API 合流（62 次调用 / `$1.13`），真实 Edge 浏览器点击 `playing→won` 通过，报告见 [docs/reports/12_21_API测试报告_8814cdf.md](docs/reports/12_21_API测试报告_8814cdf.md) | `release/html5/2026-12-21_xiyou-nverguo_v1.0.0_8814cdf/` |
| **Godot 4 全链路真实 API `RELEASED`（基线版）** | `new-SE@665a5a5` (2026-12-22) | 6/6 组真 API 合流，本机 Godot 4.7.2 无头导入与主场景终局断言通过 | `release/godot/2026-12-22_one-click-door-godot_v1.0.0_665a5a5/` |
| **Godot 4 全链路真实 API `RELEASED`（`v3 + XINTEG-STATIC-01` + 动态模型池）** | `new-SE@1ff7725` (2026-12-25) | **9/9 必需组全真 API 合流**（`--model-claims` 跨厂商动态模型池，158 次计费调用 / `$12.03`）、**`XINTEG-STATIC-01` 全部 3 项接缝硬门 `REAL PASS`**、`QA-FINAL`（`glm-5.4`）+ 本机 Godot 4.7.2 无头入口 `playing→won` 与 `runtime_integration.gd` 全过（125 文件），报告见 [docs/reports/12_25_L2_fullchain_godot_released_report.md](docs/reports/12_25_L2_fullchain_godot_released_report.md) | `release/godot/2026-12-25_one-click-door-godot_v1.0.0_1ff7725/` |
| **`1.0.0` 架构收口与 UI 重构** | `new-SE@a638769` (2026-12-26) | 完成原生多厂商 HTTP 支持与通用 `ModelPoolStore` 默认发现、L2/L3 四大巨石文件零行为改动拆分、顶部验收条精简、统一三层项目中文名、通用自由 DAG（`workflow-dag/v2`）与实时岗位工作位看板；全量 L0 门禁 **143/143 模块全绿** | Tag **`1.0.0`** |

> **诚实边界**：`1.0.0` 达成 `RELEASED` 的实跑中伴随缺陷修复与渠道额度切换在同一隔离目录断点续跑收敛（含审计留痕的 `operator_auto_approval` / `--allow-operator-reopen`）；「从零无断点一键跑通」纯净复验及本机 Godot GUI 人工目视手感试玩仍在持续跟进。

---

## 二、三层解耦架构

物理拆分为 **2 个共享底座** + **3 个零跨层导入的独立层**，层间仅通过契约与 HMAC-SHA256 签名的 `exec-protocol/v2` 协议通信：

```mermaid
flowchart LR
    U["用户想法"] --> L1["L1 讨论层<br/>deliberation/<br/>决定 What"]
    L1 -->|"冻结 HandoffBundle<br/>(GDD + 四表 + 符号闭合)"| L2["L2 编排与验收控制面<br/>orchestrator/<br/>决定 How / Who / When / Verify"]
    L2 -->|"E1 授权开工令<br/>(exec-protocol/v2)"| L3["L3 独立执行层<br/>execution_plane/<br/>11 角色生产 · 审校 · 总合流"]
    L3 -->|"E8 审计回执 + 接缝回执<br/>+ QA-FINAL 真实入口"| L2
    L2 -->|"G3 Change Request<br/>Delta RFC"| L1
    L3 --> R["release/<br/>RELEASED 游戏成品"]
```

- **共享底座 `se_contracts/` & `se_llm/`**：契约 Schema、规则运行时（`rule_runtime.mjs` / `.gd`）、场景回放、接缝检查、`exec-protocol/v2`、多厂商 HTTP 传输单一事实源（OpenAI 兼容 / Google Gemini 原生 / Anthropic 原生 Messages / DeepSeek / Magpie / Ollama / LM Studio）与本地 CLI 运行时（`agy-cli` / `codex-cli` / `claude-cli` / `gemini-cli`）。
- **L1 讨论层（`deliberation/`，默认 `:8765`）**：Step 0–5 圆桌流程（轻量定界 → 纯角度抽卡与融合 → 双主干游戏树骨架 → 单遍填表 → 写后硬规则审计 → 人类终审冻结），配套白板设计图与「我想说」人类实时发言区。
- **L2 编排层（`orchestrator/`，默认 `:8000`）**：**零生产型 Worker**，仅内置 2 个独立 LLM 角色（`ROLE_DAG_ARCHITECT` 与双盲 `ROLE_QA_INTEG`）；其余 DAG/CPM 排期、R-02 垂直切片闸门、E12 减重、单一验收契约（`acceptance-basis/v3`）、跨模块 `XINTEG` 接缝审计与故障归因（`fault_localizer.py`）均为 0-Token 确定性引擎。前端提供 **通用自由 DAG（`workflow_dag.js`）**、甘特图、版本变更、契约与治理及独立全屏架构画布 `/architecture/`。
- **L3 执行层（`execution_plane/`，默认 `:8081`）**：11 个独立角色（程序/叙事/美术/音频四工种生产 + 异构审校 + 分派 + 合流 + 总合流 QA），总合流器（`total_merger.py`）增量合入隔离总工程并维护 `total_seam_receipts` 台账；`QA-FINAL` 执行真实引擎入口硬门（HTML 用真实 Edge/Chrome 点击，Godot 用本机 4.7.x 无头导入 + 主场景运行 + 终局断言）。配套实时大屏 `/screen/` 与 5 大岗位工作位看板。

---

## 三、快速启动

### 环境依赖
- Python 3.11+（`pip install -r requirements.txt`：主要依赖 `pydantic`、`PyYAML`、`websocket-client`）
- Node.js 18+（运行前端断言与 HTML5 无头回放）
- 可选：Godot 4.7.x 控制台可执行文件（`GODOT_BIN` 或 `SE_GODOT_EXECUTABLE`）用于 Godot 真实入口验证

### 一键启动三层统一工作台（离线 Mock，零 API Key 开箱体验）

```powershell
# 一键拉起 L3 执行服务 (8081) + L1/L2 Studio 门户 (8080，反向代理 /execution/* 与 /screen/*)
python run_all.py --mock --demo-seed --studio-port 8080 --execution-port 8081
```

若本机 `8080` 被占用，可换端口（例如 `--studio-port 18080 --execution-port 18081`）。启动后访问：
- **Studio 统一工作台**：`http://127.0.0.1:8080/`（顶部切换 `01 策划构思` / `02 制作排程` / `03 执行产出` / `模型中心` / `引擎插件`）
- **实时大屏**：`http://127.0.0.1:8080/screen/`
- **独立启动各层**：
  ```powershell
  python deliberation_app.py --mock --port 8765   # L1 策划讨论层
  python app.py --mock --port 8000                # L2 编排控制面
  python execution_app.py --execution-template examples/execution/xiyou_v2_full.yaml --port 8081   # L3 执行层
  ```

### 真 API 运行与动态模型池
去掉 `--mock` 即可走真实模型。平台支持在 Studio「**模型中心**」扫描本机网关/CLI 或填写任意厂商端点（**密钥仅经环境变量注入，不入库、不提交**）：
- 常用环境变量：`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`GEMINI_API_KEY` / `GOOGLE_API_KEY`、`DEEPSEEK_API_KEY`、`MAGPIE_API_KEY`
- 本地免密网关：`ollama`（`127.0.0.1:11434/v1`）、`lmstudio`（`127.0.0.1:1234/v1`）
- 导出统一模型认领表供 CLI 全链脚本复用：
  ```powershell
  python tools/export_model_claims.py -o model_claims.json
  python tools/run_fullchain_godot.py --model-claims model_claims.json dry-config
  ```
- **禁用模型全局强拦截**：`se_contracts/model_pool.py` 的 `BANNED_MODELS`（如 `qwen3.7-plus`、`deepseek-v4-pro`）在所有自动发现与认领入口无条件拦截。

### 直接试玩已归档成品
- **Godot 4（`v3 + XINTEG-STATIC-01` 全链 `RELEASED`）**：
  ```powershell
  & "<Godot_4.7.x_path>" --path "release\godot\2026-12-25_one-click-door-godot_v1.0.0_1ff7725\game"
  ```
- **HTML5（`8814cdf` 全链 `RELEASED`）**：进入 `release/html5/2026-12-21_xiyou-nverguo_v1.0.0_8814cdf/game/`，执行 `node tools/serve.mjs` 后浏览器打开即可游玩。

---

## 四、引擎插件（HTML5 / Godot 4）

- `plugins/engines/html5-web/`：HTML5 Canvas 2D / Vanilla JS，零构建，注入 Node 无头回放与真实浏览器入口门。
- `plugins/engines/godot4-2d/`：Godot 4（2D / GDScript），自动探测本机 Godot 4 CLI，注入 `res://tools/*.gd` 无头回放/单测/性能探针与共享 `rule_runtime.gd`。
  > **说明**：Godot 插件如需操控 Godot 编辑器，需用户**自行安装并启用 Godot AI MCP 插件（`addons/godot_ai`）**；平台不会代为安装、启用或伪造连接。扩展说明见 [docs/ENGINE_PLUGIN_SDK.md](docs/ENGINE_PLUGIN_SDK.md)。

---

## 五、测试与质量门禁

```powershell
# 全量 L0 门禁（143 个测试模块并行执行，1,392 ran / 0 failures / 0 errors）
python tools/test_gate.py full --jobs 8

# 前端 JS 契约、架构画布与自由 DAG 断言
node tests/ui_truth_frontend.test.mjs
node tests/test_arch_viz_frontend.mjs
node tests/test_workflow_dag_frontend.mjs

# 全链脚本无泄漏配置自检（零产品导入、零禁用模型）
python tools/run_fullchain_godot.py dry-config
```

---

## 六、仓库目录地图

```text
software-engineering-team4/
├── README.md / AGENTS.md / requirements.txt
├── run_all.py                          # 一键并发启动 L3 (8081) + Studio 门户 (8080)
├── studio_app.py / deliberation_app.py / app.py / execution_app.py
├── se_contracts/                       # 共享契约底座（schema / protocol v2 / level2_qa / scenario_runner / seam_runner / templates）
├── se_llm/                             # 共享模型传输底座（http_client 多厂商单一事实源 / cli_client / discovery）
├── model_library.py                    # 统一动态模型池与三层认领（ModelPoolStore）
├── deliberation/                       # L1 策划讨论层（Step 0–5 / 圆桌 / 白板 / 冻结交接）
├── orchestrator/                       # L2 编排与独立验收控制面（engine + 7 模块 / descoping + 3 模块 / topology workflow-dag/v2）
├── execution_plane/                    # L3 独立执行层（service + 8 模块 / total_merger + 4 模块 / capacity / ai / release_entry）
├── engine_plugins/ & plugins/engines/  # 引擎插件接口与 godot4-2d / html5-web 插件
├── studio/ & studio_frontend/          # 统一门户、模型中心与引擎插件面板
├── deliberation_frontend/ & frontend/  # L1 / L2 / L3 可视化前端（含 workflow_dag.js、architecture.html、screen.html）
├── tools/                              # 门禁工具 test_gate.py、export_model_claims.py、run_fullchain_godot.py
├── release/                            # 真实 API 已跑通并验收归档的游戏成品库（严禁放 Mock）
├── herme/                              # 给新成员 / 老师 / 评委的 5 分钟速览中心
├── docs/                               # 规范、契约、UI 对齐规格书与 docs/reports/ 历史实测报告
├── examples/ & fixtures/               # 执行模板与标准双版本交接包夹具
└── tests/                              # 143 个 Python 单测模块 + 3 套 Node 前端验证套件
```

## 七、核心文档索引

| 文档 | 用途 |
|---|---|
| [herme/README.md](herme/README.md) | 5 分钟项目全景、团队分工、目录说明与演示指南 |
| [AGENTS.md](AGENTS.md) | AI 与成员协作规矩、分工边界、架构账本与防复发规范 |
| [release/README.md](release/README.md) | 真 API `RELEASED` 成品总台账与入库标准 |
| [docs/layer1_to_orchestrator_contract.md](docs/layer1_to_orchestrator_contract.md) | L1 → L2 冻结交接包契约（`layer1-handoff/v1.2`） |
| [docs/deliberation_layer_spec.md](docs/deliberation_layer_spec.md) | L1 讨论层工程规范 |
| [docs/orchestrator_layer_spec.md](docs/orchestrator_layer_spec.md) | L2 编排层工程规范 |
| [docs/l3_release_hard_gate.md](docs/l3_release_hard_gate.md) | L3 发布硬门与真实入口验收规范 |
| [docs/12_26_ui_multivendor_alignment_spec.md](docs/12_26_ui_multivendor_alignment_spec.md) | 多厂商模型配置 UI 对齐交接清单 |
| [docs/ENGINE_PLUGIN_SDK.md](docs/ENGINE_PLUGIN_SDK.md) | 游戏引擎插件扩展 SDK 说明 |

> **历史基线归档**：早期重构前基线（v1.0 CLI、v3.0 平台、`hollow_grapple/` 切片及 v4.0–v4.3 文档）完整保留在注解标签 **`archive/v4.3-pre-reset`**；首个治理里程碑保留在 **`0.0.1`**。

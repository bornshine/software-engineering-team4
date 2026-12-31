# TYCHE · 多智能体游戏生成系统（软件工程实践第四组）

![TYCHE](docs/assets/brand/tyche-readme-header.png)

> 输入一个游戏想法，经 **策划构思（L1）→ 制作排程与验收控制（L2）→ 独立执行与合流（L3）** 三层多智能体协作，自动产出一个**人能直接上手游玩、通过真实引擎入口验收**的 **HTML5 / Godot 4** 游戏。TYCHE 取自古希腊命运与机运女神之名，呼应讨论层以离散角度抽卡发散创意、再由三层协作把机运收束成可玩成品的设计。

[![Tag](https://img.shields.io/badge/release-1.0.0-brightgreen)](https://github.com/bornshine/software-engineering-team4/releases/tag/1.0.0)
[![L0 Gate](https://img.shields.io/badge/L0%20gate-179%2F179%20PASS-success)](#三常用命令与测试门禁)
[![UI Standard](https://img.shields.io/badge/UI%20Spec-Quiet%20Card%20Table-d4b475)](docs/ui_design_system.md)

> [!CAUTION]
> **强制开工规则（开始前必读）：模型配置与游戏技术栈没有选择清楚之前，不准开始！**
> 1. **模型配置必须明确并测通**：除离线 `--mock` 演示模式外，开始策划或制作前必须先在顶部 **「模型中心」** 扫描/配置可用模型，并点击 **「⚡ 测通当前列表」** 确认主用与备用模型处于 `✓ 实测通过` 状态（系统在运行期遇 401/429/超时会自动先探活再切到池内下一个健康模型；未配置有效模型时，前后端门禁会主动拦停启动）。
> 2. **游戏技术栈必须显式确认**：在送入制作排程（L2）的 G1 关口，必须显式选定 **HTML5 Web** 或 **Godot 4**（不可沿用未确认的默认项；若选 Godot 4，需本机已安装 Godot 4.7.x 控制台引擎）。未确认技术栈时，L2 后端与前端会以 `ERR_ENGINE_NOT_SELECTED` 拒绝启动场景准备与任务派发。

> [!TIP]
> **快速导航**：新成员 / 评委 5 分钟速览见 **[`herme/README.md`](herme/README.md)**；已通过真 API 验收的成品统一归档在 **[`release/README.md`](release/README.md)**；协作规矩见 **[`AGENTS.md`](AGENTS.md)**；全站统一视觉规范见 **[`docs/ui_design_system.md`](docs/ui_design_system.md)**。

---

## 一、使用教程：系统怎么用（从零到可玩试玩）

> 按下面的顺序一步步操作即可。第一次用建议先跑一遍 **「5 分钟体验路径」**（离线 Mock 模式，零 API Key），熟悉三层界面与操作节奏后，再切真实 API 出可玩成品。

### 快速上手：5 分钟体验路径（Mock 模式）

1. 安装依赖：`pip install -r requirements.txt`（Python 3.11+；仅 HTML5/前端断言需要 Node.js 18+）。
2. 启动离线 Mock 工作台：

```powershell
python run_all.py --mock --demo-seed --studio-port 8080 --execution-port 8081
```

3. 浏览器打开 **`http://127.0.0.1:8080/`**，确认顶栏可以在 `01 策划构思` / `02 制作排程` / `03 执行产出` 之间切换。
4. 在 `01 策划构思` 的 Step 0 输入游戏想法并选定工期，依次走完 Step 1–5 后冻结，点顶栏 `→` 送入 L2。
5. 在 `02 制作排程` 的 G1 显式选定技术栈（体验路径选 **HTML5 Web**）→ `--mock` 离线体验模式在 G1 选栈后直接准备场景并派发（无需手动批准 G2）→ 到 `03 执行产出` 点并行推进，观察实时进度与试玩窗；真实 API / 正式模式才需要在 G1 后于 G2 审批并冻结验收场景。
6. 想产出真正的可玩成品：去掉 `--mock`，先做完下面的「第 1 步（强制前置）」，再走同一套流程即可。

> 真实 API 模式启动前的检查清单：模型池已扫描并点过 **「⚡ 测通当前列表」**、主备模型有 `✓ 实测通过`、技术栈已明确选定（HTML5 Web 或 Godot 4）。缺一项系统会门禁拦停，不会带着错误配置硬跑。

### 第 0 步：准备环境与启动工作台

1. **安装依赖**：
   - Python 3.11+：`pip install -r requirements.txt`（核心依赖 `pydantic`、`PyYAML`、`websocket-client`）
   - Node.js 18+：用于 HTML5 规则回放、前端断言与无头浏览器试玩
   - 可选：Godot 4.7.x（通过 `GODOT_BIN` 或 `SE_GODOT_EXECUTABLE` 指定，仅选择 Godot 4 技术栈时需要）
2. **启动统一工作台（Studio + 独立 L3 执行服务）**：

```powershell
# 真实 API 模式（自动识别 L3 传输绑定，默认开启极速精简校验与并发度 4）
python run_all.py

# 离线 Mock 体验模式（零 API Key，开箱体验全流程与 UI）
python run_all.py --mock --demo-seed --studio-port 8080 --execution-port 8081
```

启动成功后打开浏览器访问 **`http://127.0.0.1:8080/`**（统一三层工作台，顶部切换 `01 策划构思` / `02 制作排程` / `03 执行产出`；独立只读大屏见 `http://127.0.0.1:8080/screen/`）。

---

### 第 1 步（强制前置）：配好模型池 & 选定技术栈

> 未完成这一步，系统门禁会阻止你启动真实制作。

1. **配置并测通模型（右上角「模型中心」）**：
   - 支持本机网关（Magpie / Ollama / LM Studio）、原生 HTTP 厂商（OpenAI 兼容 / Google Gemini / Anthropic / DeepSeek，密钥只读环境变量不入库）及本地 CLI 运行时（`agy-cli` / `codex-cli` / `claude-cli` / `gemini-cli`）。
   - 常用环境变量：`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`GEMINI_API_KEY`、`DEEPSEEK_API_KEY`、`MAGPIE_API_KEY`。
   - 勾选启用后，务必点击 **「测通当前列表」**：系统会并发实测连通性并持久化 `ok / fail`，自动排除 401/429/超时坏模型，并在运行期故障时**先探活验证、再切换至下一个健康模型**。
   - **禁用模型强拦截**：`se_contracts/model_pool.py` 的 `BANNED_MODELS` 在所有发现与分配入口无条件屏蔽。
2. **明确目标技术栈（右上角「引擎」及 L2 G1 关口）**：
   - **HTML5 Web（推荐快速出 MVP）**：零构建、浏览器直接打开试玩窗、Node 无头回放即开即用。
   - **Godot 4（2D / GDScript）**：需本机就绪 Godot 4.7.x 引擎；如需操控 Godot 编辑器，需用户自行安装启用 `addons/godot_ai` MCP 插件。

---

### 第 2 步：`01 策划构思`（L1 讨论层）

1. 在 **Step 0** 输入你的游戏想法，**设定项目规定工期（`target_dev_hours`，如 `12h / 24h / 48h / 不限`）**，系统会自动把工期约束写入冻结交接包并传给编排层动态排程。
2. 依次完成 **Step 1 抽卡融合 → Step 2 骨架与争议定案 → Step 3 填表 → Step 4 符号闭合审计 → Step 5 冻结交接**：
   - 可随时点击 **「✎ 我想说」** 插入人类导演意见，或打开 **「设计图」** 浏览白板草图；
   - 点击右下角 **「💬 AI 讨论实况」** 可实时围观/复现策划团队发言；
   - Step 5 冻结后会生成带规范化 SHA-256 哈希与符号闭合校验的 `HandoffBundle`（位于 `handoff/<project_id>/<spec_version>/`）。
3. 点击顶栏箭头 **`→`** 一键将冻结交付包送入制作排程（L2）。

---

### 第 3 步：`02 制作排程`（L2 编排层）

1. **确认 G1 技术栈**：在顶部行动条显式点选 **HTML5 Web** 或 **Godot 4** 并确认（未选前启动按钮禁用）。
2. **DAG 架构师建图（严禁静默降级）**：
   - L2 读取 L1 的 `tree_path` 需求树、共享符号与 `target_dev_hours`，按**垂直切片组件 + 树距离（LCA）耦合**规划模块 DAG，保留同场景系统/叙事/美术/音频内聚，为共享角色/UI 母版建立前置锚点依赖。
   - 真实 API 建图若遇网关错误，会自动通过模型池**先探活换健康模型重试**；全部失败时**显式报错停机**（`ERR_ARCH_PLAN_FAILED`），绝不静默降级为机械碎块图。
3. **批准 G2 验收场景并派发（真实 API / 正式模式）**：查看人话摘要后点击批准，系统冻结 `acceptance-basis/v3` 并通过 `exec-protocol/v2` 向 L3 下发 E1 开工令；`--mock` 离线体验模式在 G1 选栈后直接准备场景并派发，无需手动批准 G2。
4. **查看全局进度与多 Agent 实况**：
   - 主画布支持横拖竖列 DAG 视图，五态动效清晰区分 **执行中（绿光流动）/ 就绪待办（暖金）/ 未开始（暗虚线）/ 已完成（青绿）/ 阻塞（朱红）**；
   - **右下角悬浮「💬 多 Agent 实况室」** 在 L2 与 L3 同步常驻，实时展示所有在岗 AI 角色气泡与并行打字动态。

---

### 第 4 步：`03 执行产出`（L3 执行层）与试玩验收

1. **多组跨工种真并行推进**：
   - 点击顶部实时条或执行层顶栏的 **「⚡ 并行推进 N 组」**（`POST /api/projects/<pid>/execution/autorun_wave`），L3 按**工种互不冲突**挑选最多 4 个就绪组同时生产，仅在最终写入总工程 Git 主分支（`receive`）时按项目串行原子合流。
   - **极速精简校验（默认 `SE_EXEC_LEAN_VERIFY=1`）**：单任务与单组过程阶段只跑 **0-Token 确定性快检**（写域/文件校验、SVG/WAV 格式与波形前导静音检测、`SYS` 规则回放剧本、总工程构建冒烟、符号接缝护栏），跳过单件重复的纯文本 LLM 审校；重型独立 QA 与真机试玩统一收口于 `TG-INTEG-RUNTIME` 与 `QA-FINAL`。
2. **即时暂停大弹窗与直接试玩**：
   - 只要出现待人工审核件（`RIGID` 资产支持直览高对比度 SVG 与可拖动播放 WAV）、关口拍板或异常，任意页面都会立刻弹出全局居中大弹窗 `#studio-attention-modal` 处理；
   - 执行层主屏直接内嵌 **实时游戏试玩窗**（`/execution/api/projects/<pid>/live-preview/game/index.html`）与分任务美音画廊；
   - 全部业务组合流完成后，`TG-INTEG-RUNTIME` 装配完整可玩入口，`XINTEG-STATIC-01` 校验符号闭合与资产绑定，`QA-FINAL` 执行真实引擎入口通关验证（`playing → won`）并等待人类终审封版。

---

### 常见问题与排错（FAQ）

- **报 `ERR_MODEL_NOT_CONFIGURED` / 页面提示模型未配置**：到右上角「模型中心」配置并启用至少一个模型，点击「测通当前列表」等它变为 `✓ 实测通过`；确认对应 API 环境变量已设置（如 `OPENAI_API_KEY`、`GEMINI_API_KEY`、`DEEPSEEK_API_KEY`）。只想先看界面就用 `--mock` 模式。
- **报 `ERR_ENGINE_NOT_SELECTED` / 启动按钮不可点**：没有显式选定技术栈。到 G1 关口点选 **HTML5 Web** 或 **Godot 4** 后再启动（选 Godot 4 需本机有 Godot 4.7.x）。
- **L2 报 `ERR_ARCH_PLAN_FAILED`**：建图架构师调用全部失败，系统已按规矩不静默回退。先检查模型池并测通多个健康模型（运行期会先探活再切换），再重试建图。
- **看到 `ERR_DAG_CYCLE` 或重复任务节点**：多因历史 L1 骨架里多个系统共用同一个 `gdd_id` 导致；现已修复（Step2/3 自动归一与合并、Step4 以 `DUPLICATE_GDD_ID` 拦截、L2/L3 按 `gdd_id` 去重、Kahn 校验区分重复 ID 与真环路）。新项目按 Step 4 审计提示处理即可；旧项目可重新跑一次 L1 审计后重新冻结。
- **模型池配置不对 / 启动后没有自动刷新模型**：模型池 JSON 是机器本地持久化的（Windows 在 `%LOCALAPPDATA%\se-game-studio\model_pool.json`，Linux/macOS 在 `~/.config/se-game-studio/model_pool.json`，可用 `SE_MODEL_POOL_PATH` 覆盖）。启动与打开模型中心不会自动重扫，改动后请手动点「刷新扫描」与「测通当前列表」。
- **试玩窗打不开或样式/资源缺失**：请统一从 Studio 的 `8080` 入口访问，不要直接打开 `8081`；重启服务后刷新页面即可。测试/调试时建议用临时 `SE_MODEL_POOL_PATH`，不要污染本机模型池。
- **端口被占用或想换端口**：启动时传 `--studio-port <port> --execution-port <port>` 即可（默认 8080 / 8081）。
- **重启后之前的项目还在吗**：在。项目状态保存在 `.deliberation/`、`.orchestrator/`、`.execution_plane/` 与 `handoff/` 中，重启服务不会清空。

---

## 二、核心架构与已实证里程碑

物理拆分为 **2 个共享底座**（`se_contracts/`、`se_llm/`）+ **3 个零跨层导入的独立层**（`deliberation/`、`orchestrator/`、`execution_plane/`）：

```mermaid
flowchart LR
    U["用户想法 + 工期"] --> L1["L1 讨论层<br/>deliberation/<br/>决定 What + tree_path"]
    L1 -->|"冻结 HandoffBundle"| L2["L2 编排控制面<br/>orchestrator/<br/>G1技术栈 · 垂直切片DAG · G2冻结"]
    L2 -->|"E1 开工令 (exec-protocol/v2)"| L3["L3 独立执行层<br/>execution_plane/<br/>多组并行生产 · 串行总合流 · 试玩窗"]
    L3 -->|"E8 回执 + XINTEG + QA-FINAL"| L2
    L2 -->|"G3 变更单 Delta RFC"| L1
    L3 --> R["release/<br/>真 API 验收成品"]
```

| 里程碑 | 基线 | 验证结果 | 成品/位置 |
|---|---|---|---|
| **HTML5 全链路真 API `RELEASED`** | `new-SE@8814cdf` (2026-12-21) | 6/6 组真 API 合流，真实 Edge 点击 `playing→won` 通过 | `release/html5/2026-12-21_xiyou-nverguo_v1.0.0_8814cdf/` |
| **Godot 4 全链路真 API `RELEASED`（`v3 + XINTEG-STATIC-01`）** | `new-SE@1ff7725` (2026-12-25) | 9/9 组真 API 合流、`XINTEG-STATIC-01` 3 项硬门 `REAL PASS`、Godot 4.7.2 无头 `playing→won` 通过 | `release/godot/2026-12-25_one-click-door-godot_v1.0.0_1ff7725/` |
| **并行波次 + 模型池探活 + 跨层实况室 + 极速校验与 SVG MVP 实跑** | `new-SE` (2026-12-28) | 多组并行 `autorun_wave` + 先探活再切模 + 跨层 L2/L3「多 Agent 实况室」+ 启动前置门禁 + 禁用建图静默回退 + 树状切片内聚；全量 L0 门禁 **148/148 PASS（1,431 ran / 0 failures）**；真 API 跑通 `proj-040363` HTML5 SVG 游戏 **31/31 组（53/53 任务，152 SVG + 78 WAV，Edge 无头零报错）** | `.execution_plane/total_integration/proj-040363/v1.0.0/repo/game/` |
| **三层项目对齐 + DAG 真重规划 + 增量返工 + L1→L2 环路误报根治** | `new-SE` (2026-12-29) | 三层项目清单统一为 `L1∪L2∪L3` 真相源；DAG `force=true` 真重规划、G2/派发后锁定、旧存档禁止回灌 `deterministic`；`control(step)` 自动结算 E8 解锁下一波；`INTEG-RUNTIME` 返工携带被拒原文走增量补丁 + 36,000 字推理护栏/长度截断立即切模；模型池改为机器本地持久化、测试强制临时 `SE_MODEL_POOL_PATH` 隔离；历史重复 `gdd_id` 被 Kahn 误报为环路的根因已根治（Step2/3 归一 + Step4 `DUPLICATE_GDD_ID` 阻断 + L2/L3 按 `gdd_id` 去重）；全量 L0 门禁 **179/179 PASS（1,710 ran / 14 skipped / 0 failures）** + 4 套前端 JS 测试全绿（含 `test_arch_viz_frontend` 641 checks） | `docs/12_28_live_playtest_backlog.md` |

---

## 三、常用命令与测试门禁

```powershell
# 独立启动各层（按需单独调试）
python deliberation_app.py --mock --port 8765
python app.py --mock --port 8000
python execution_app.py --execution-template examples/execution/xiyou_v2_full.yaml --port 8081

# 导出模型认领表供 CLI 全链脚本使用
python tools/export_model_claims.py -o model_claims.json
python tools/run_fullchain_godot.py --model-claims model_claims.json dry-config

# 全量 L0 Python 质量门禁（全部单测模块并行）
python tools/test_gate.py full --jobs 8

# 全量前端 JS 断言套件（4 套）
node tests/ui_truth_frontend.test.mjs
node tests/test_agent_chat_frontend.mjs
node tests/test_workflow_dag_frontend.mjs
node tests/test_arch_viz_frontend.mjs
```

### 直接试玩已归档成品
- **Godot 4**：`& "<Godot_4.7.x>" --path "release\godot\2026-12-25_one-click-door-godot_v1.0.0_1ff7725\game"`
- **HTML5**：进入 `release/html5/2026-12-21_xiyou-nverguo_v1.0.0_8814cdf/game/`，执行 `node tools/serve.mjs` 后浏览器打开。

---

## 四、仓库目录与核心文档

```text
software-engineering-team4/
├── README.md / AGENTS.md / requirements.txt
├── run_all.py                          # 一键拉起独立 L3 (8081) + Studio 门户 (8080)
├── studio_app.py / deliberation_app.py / app.py / execution_app.py
├── se_contracts/                       # 共享契约、规则运行时、场景回放（支持比较运算符）、接缝检查
├── se_llm/                             # 多厂商 HTTP / CLI 模型传输单一事实源
├── model_library.py                    # 动态模型池、连通性探活与先探活再切模（ModelPoolStore）
├── deliberation/                       # L1 策划讨论层（Step 0–5、工期设定、圆桌、白板、冻结交接）
├── orchestrator/                       # L2 编排层（无静默回退建图、树状切片、前置门禁、拓扑）
├── execution_plane/                    # L3 执行层（多组并行波次、串行总合流、极速校验、实时试玩）
├── engine_plugins/ & plugins/engines/  # HTML5 Web / Godot 4 引擎插件
├── studio/ & studio_frontend/          # 统一门户、跨层实时条、全局待审大弹窗、L2/L3 多 Agent 实况室
├── deliberation_frontend/ & frontend/  # L1 / L2 / L3 前端界面
├── tools/                              # 门禁与全链脚本（test_gate.py / export_model_claims.py / run_fullchain_godot.py）
├── release/                            # 真 API 验收成品库
├── herme/                              # 5 分钟速览中心
├── docs/                               # 契约、UI 设计规范（docs/ui_design_system.md）与实测清单
└── tests/                              # 170+ Python 单测模块与 4 套 Node 前端测试
```

| 文档 | 说明 |
|---|---|
| [docs/ui_design_system.md](docs/ui_design_system.md) | 全站唯一强制 UI 设计与视觉统一规范（含 L2/L3 多 Agent 实况室与五态 DAG 规范） |
| [AGENTS.md](AGENTS.md) | AI 与成员协作规矩、架构账本与防复发规范 |
| [herme/README.md](herme/README.md) | 5 分钟项目全景、团队分工与演示指南 |
| [release/README.md](release/README.md) | 真 API `RELEASED` 成品总台账 |
| [docs/12_28_live_playtest_backlog.md](docs/12_28_live_playtest_backlog.md) | 2026-12-28 实测问题、架构改造与延后项总台账 |
| [docs/ENGINE_PLUGIN_SDK.md](docs/ENGINE_PLUGIN_SDK.md) | 游戏引擎插件扩展 SDK 说明 |

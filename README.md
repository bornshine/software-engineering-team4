# 游策工作台（多智能体游戏生成系统）

基于 [docs/PRODUCT_PLAN.md](docs/PRODUCT_PLAN.md) 搭建的**单后端（Python + FastAPI + SQLite WAL）+ 单前端（Vite + TypeScript + React）**多智能体游戏生成系统。输入游戏想法，经 **L1 策划构思 → L2 制作排程与验收控制 → L3 隔离执行与试玩** 三层协作流水线，产出可直接上手游玩的游戏。

后端与 `/api/v1/*` 契约从零实现；前端统一 SPA 的视觉与交互**按旧版 `studio_frontend/`、`deliberation_frontend/`、`frontend/` 1:1 复刻**（原样保留旧版 DOM 结构、类名、布局与交互，不使用 iframe 嵌套，旧版 CSS 已作用域隔离到 `frontend_v2/src/styles/legacy/`）。

## 目录结构

- `docs/PRODUCT_PLAN.md` — 产品方向与已确认产品规则的权威来源
- `docs/ENGINEERING_BASELINE.md` — 当前阶段的精简工程基线（三层职责、最小不变量、现阶段非目标）
- `docs/archive/` — 已归档的历史评议稿，仅作追溯，不是当前验收依据
- `contracts/api_contract.json` — 前后端唯一接口契约清单（65 条 `/api/v1/*` 路由 + 4 类 SSE 帧 + 6 大能力槽位）
- `backend/` — 单后端服务（FastAPI + Pydantic v2 + SQLite WAL + 多厂商动态模型池 + 可插拔引擎/资产插件 + L1/L2/L3 引擎 + 全套自动化验收测试）
- `frontend_v2/` — 统一「沉静卡牌桌」Vite + TypeScript + React SPA（1:1 复刻旧版工作台、L1 牌桌、L2 排程、L3 产出，承载 `/`、`/architecture` 全屏画布、`/screen` 实时大屏）
- `plugins/engines/` — 外部本地游戏引擎插件热发现目录
- `studio_frontend/`、`deliberation_frontend/`、`frontend/` — 旧版前端 1:1 视觉与交互基线（待人工验收后可清理）

## 快速启动

### 1. 构建前端并由单后端同源托管（推荐，单端口 `:8000`）

```powershell
# 构建前端产物到 frontend_v2/dist
Set-Location frontend_v2
pnpm install
pnpm run build

# 启动单后端（自动同源托管 /, /architecture, /screen 及 /api/v1/*）
Set-Location ..\backend
uv sync --python 3.12
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

浏览器访问 `http://127.0.0.1:8000`。

### 2. 前端热更新开发模式

```powershell
# 终端 1：启动后端 (:8000)
Set-Location backend
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# 终端 2：启动 Vite 开发服务器（自动代理 /api 到 :8000）
Set-Location frontend_v2
pnpm run dev
```

### 3. 运行全量自动化验收测试

```powershell
Set-Location backend
uv run pytest -v
```

测试默认完全隔离在临时目录，绝不读写用户本机模型池配置（`~/.gamecraft_workbench/model_pool.json`）或工作区 `.data/` 目录。

## 真实 API 密钥配置

系统遵循零密钥落盘原则：模型池仅持久化环境变量名（不保存明文 Key）。在运行后端前配置对应厂商环境变量即可，例如：`OPENAI_API_KEY`、`GEMINI_API_KEY`、`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`；本机 Ollama / LM Studio 支持免 Key 直连。

在模型中心选择厂商即可配置直连 API。OpenAI 兼容服务使用自定义接口类型，填写服务提供的基础 URL、模型 ID 和密钥环境变量名。本机网关可以通过刷新扫描发现，也可以按同样方式手动添加回环地址。

HTTP 模型默认启用流式，可按端点设置流式开关、单模型预算、首个输出上限和流空闲上限。后端使用 `WORKBENCH_LLM_REQUEST_TIMEOUT_SEC` 限制一次逻辑请求的总耗时，默认 600 秒，涵盖排队、重试和备用模型。自动备用切换只影响当次请求，模型中心手动切换才修改岗位绑定。

## 模型中心与真实测通

- **本机扫描**：显式点击「↻ 刷新扫描」后探测 Magpie 本地网关（`127.0.0.1:3425` 优先，兼容 `8045`）、Ollama（`11434`）、LM Studio（`1234`）、自定义 OpenAI 兼容反代地址，以及本机 `agy` / `claude` / `codex` / `gemini` CLI；启动时不会自动联网探测。
- **真实测通**：每条模型支持单独「测通」与「⚡ 测通当前列表」批量并发实测；CLI 会执行一次最小真实调用（不是只看 `--version`），HTTP/本地网关会执行真实推理探针，失败原因内联展示；「停用失败模型」可一键移出候选池。
- **三层岗位配置**：支持 4 套路由策略与 6 大能力槽位手动指定、单模型一键全托管、跨家族审校隔离告警、候选模型池勾选/编辑/高级能力档位、滚动耗时与一次通过率统计（回灌 L2 时间成本排期）。
- **隔离执行**：本地 CLI 在独立临时目录中运行，默认只读/不越界修改仓库文件。

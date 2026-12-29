# AGENTS.md — 游策工作台（`rebuild/backend-v2`）

本仓库已依据 [docs/PRODUCT_PLAN.md](docs/PRODUCT_PLAN.md) 构建单后端与统一前端：后端与 `/api/v1/*` 契约完全从零实现；前端视觉与交互**以旧版三套前端为 1:1 复刻基线**（用户明确要求与老版界面一模一样）。

## 仓库结构

- `docs/PRODUCT_PLAN.md`：项目**唯一权威产品规划书**（稳定基线，未经用户确认不改动）
- `contracts/api_contract.json`：前后端唯一 `/api/v1/*` 接口契约清单（由 `backend/tests/test_contract_drift.py` 双向防漂移守护）
- `backend/`：单后端服务（Python 3.12 + FastAPI + Pydantic v2 + SQLite WAL + 单项目 SSE + 6 槽位动态模型池 + HTML5/Godot4 引擎插件 + L1/L2/L3 引擎）
- `frontend_v2/`：统一前端 SPA（Vite + TypeScript + React，原样复刻旧版「沉静卡牌桌」的 DOM 结构、CSS 类名与交互，承载 `/`、`/architecture`、`/screen`；`src/styles/legacy/` 为旧版 CSS 的作用域隔离副本）
- `plugins/engines/`：外部游戏引擎插件热加载目录
- `studio_frontend/`、`deliberation_frontend/`、`frontend/`：旧版前端 1:1 视觉与交互参照基线（**只作界面复刻依据**，不引入旧后端、旧接口或 iframe 嵌套；待用户验收后可清理）

## 启动与验收命令

- 后端全量测试（含双向契约防漂移、无头 Edge 7 项硬门与全链路 E2E）：
  `Set-Location backend; uv run pytest -v`
- 前端类型检查与生产构建：
  `Set-Location frontend_v2; pnpm run build`
- 单端口同源启动：
  `Set-Location backend; uv run uvicorn app.main:app --host 127.0.0.1 --port 8000`

## 协作准则

- **界面 1:1 复刻老版**：前端改动必须对照 `studio_frontend/`、`deliberation_frontend/`、`frontend/` 的 DOM、类名、布局与文案，禁止另起新版设计或擅自简化版式；数据统一通过新 `/api/v1` 契约接入。
- **前后端能力一一对应**：前端每个按钮都必须有真实后端接口或纯本地 UI 行为支撑，不做假按钮；后端已有的能力（含模型真实测通、受控升版、复审等）必须在前端有入口。
- **信息诚实，严禁瞎编**：真实 API 模式下绝不静默退回写死模板；仅在真实后台任务执行中展示运行绿灯。
- **唯一契约，零漂移**：新增或调整任何接口必须同步更新 `contracts/api_contract.json`、后端路由与前端 `src/api/*`，并通过 `test_contract_drift.py` 校验。
- **测试隔离**：所有测试必须使用临时目录（`WORKBENCH_DATA_DIR`、`WORKBENCH_MODEL_POOL_PATH`），严禁污染用户本机配置与 `.data/`。

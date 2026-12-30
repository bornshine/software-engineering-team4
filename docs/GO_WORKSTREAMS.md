# 并行实现工作流与接口冻结（REV/HUM/TWK/ST/CON/BUD）

> 状态：2026-12-30 本轮并行实现已完成（40 条规则落地，契约与代码/前端零漂移），本文件保留为接口冻结记录；冲突时以 `docs/PRODUCT_PLAN.md` 的规则原文为准，`docs/ENGINEERING_BASELINE.md` 给当前阶段底线。
> 目标：把 40 条规则落实现并用带规则编号的测试锁定；同时保持 `frontend_v2` 与 `/api/v1` 契约零漂移。

## 1. 硬约束

- 唯一产品规则来源 `docs/PRODUCT_PLAN.md`（不要修改它）；工程底线 `docs/ENGINEERING_BASELINE.md`。
- 任何 `/api/v1` 路由新增/调整必须同时改：后端路由、`contracts/api_contract.json`、`frontend_v2/src/api/contract.ts`（+ `types.ts`/`client.ts`），并通过 `backend/tests/test_contract_drift.py`。
- 测试必须用 `tmp_path`/`isolated_settings`/`client` fixture 隔离，不污染 `.data/` 与用户配置。
- 前端 1:1 复刻旧版视觉/DOM/类名（`frontend_v2/src/styles/legacy/*` 与 `studio_frontend/` 为参照基线），不另起新设计，不引入旧后端。
- 只改自己名下的文件；需要改别人文件时写进最终报告，不要越界写。

## 2. 接口冻结（所有 agent 共同遵守）

### 2.1 新增 6 条路由（api-runtime 实现后端+契约，frontend 实现客户端）

| 方法/路径 | 请求 | 响应 | 说明 |
| --- | --- | --- | --- |
| `GET /api/v1/projects/{project_id}/governance/decisions` | 无 | `HumanDecisionListResponse` (`project_id`, `items: HumanDecision[]`) | 人工决定记录（HUM-07），数据库顺序 |
| `GET /api/v1/projects/{project_id}/governance/jobs` | 无 | `JobListResponse` (`project_id`, `items: JobRecord[]`) | 作业记录（CON-02） |
| `POST /api/v1/projects/{project_id}/governance/impact` | `ImpactPreviewRequest` | `ImpactPreview` | 影响范围预览（ST-07），只读预览不写状态 |
| `POST /api/v1/projects/{project_id}/l3/recovery` | `RecoveryActionRequest` | `L3State` | 恢复动作 `reverify`/`rerun`（CON-07/ST-08），委托 `L3Engine.apply_recovery_action(project_id, req)` |
| `GET /api/v1/projects/{project_id}/l3/tasks/{task_id}/candidate` | 无 | `TaskCandidateResponse` | 任务候选产物视图（HUM-02/04/08），委托 `L3Engine.get_task_candidate(project_id, task_id)` |
| `POST /api/v1/projects/{project_id}/l3/tasks/{task_id}/candidate/check` | `CandidateCheckRequest` | `CandidateCheckResponse` | 候选快照确定性检查（HUM-08），委托 `L3Engine.check_task_candidate(project_id, task_id, req)` |

- `CandidateCheckResponse` 定义在 `backend/app/models/l3.py`（l3-rules 负责）：
  `project_id: str, task_id: str, candidate_id: str = "", candidate_version: int = 0, candidate_fingerprint: str = "", passed: bool = False, issues: list[str] = [], preview_index_html: str = "", mock: bool = False`
- 前端 `frontend_v2/src/api/contract.ts` 路由键名固定：
  `governanceDecisions(projectId)`、`governanceJobs(projectId)`、`governanceImpact(projectId)`、`l3Recovery(projectId)`、`l3TaskCandidate(projectId, taskId)`、`l3TaskCandidateCheck(projectId, taskId)`；
  `client.ts` 方法名固定：`listDecisions`、`listJobs`、`previewImpact`、`applyRecovery`、`getTaskCandidate`、`checkTaskCandidate`。

### 2.2 跨模块服务接口（签名冻结）

`app/services/projects.py`（api-runtime 负责实现与维护）：
- `start_job(project_id, *, layer: str, operation: str, actor: str = "人类导演", target: str = "", job_id: str = "", current_step: str = "", client_request_id: str = "") -> JobRecord`（已落地：创建 running 作业、写入 jobs 表、把同项目旧 running 作业标 interrupted）
- `update_job(job_id, *, status=None, current_step=None, result_summary=None, error=None) -> None`（已落地）
- `finish_job(job_id, *, status="completed", result_summary="", error="", current_step=None) -> None`（已落地）
- `list_jobs(project_id) -> list[dict]`、`list_decisions(project_id) -> list[HumanDecision]`、`record_decision(...)`、`invalidate_decisions(...)`、`save_plan_approval(...)`、`save_l2_l3_transaction(...)` 已存在。
- 规则：l2/l3/l1 引擎的长任务（`generate_plan`、`inspect_slice`、`open_adjudication`、`decide_adjudication` 触发 LLM 的分支、`run_waves`、`rerun_group`、`review_task`、`rollback_task`、`run_final_verify`、`gate_release`、L1 `fill/audit`）必须在开始时 `self.projects.start_job(project_id, layer="l2"/"l3"/"l1", operation="<动作名>", actor=req.actor if available, target=<target id>, client_request_id=<request id>)`，结束时（含异常）`finish_job(job_id, status="completed"/"failed", result_summary=..., error=...)`；异常路径尽量用 try/finally/except。幂等重试（相同 `client_request_id`）不得新建重复生效的作业。

`L3Engine`（l3-rules 实现）：`apply_recovery_action(project_id: str, req: RecoveryActionRequest) -> L3State`；`get_task_candidate(project_id: str, task_id: str) -> TaskCandidateResponse`；`check_task_candidate(project_id: str, task_id: str, req: CandidateCheckRequest) -> CandidateCheckResponse`。
`app/services/governance.py`（l2-rules 负责）：`compute_impact_preview(l2, *, project_id, action, group_id="", task_id="", rework_group_ids=None) -> ImpactPreview` 签名保持不变；`ensure_budget_ledger/init_budget_ledger/sync_budget_ledger/append_budget_event/authorize_budget/budget_context/project_budget_blocked/compute_plan_fingerprint` 现有签名不变（允许新增可选参数）。

### 2.3 文件所有权

| 工作流 | 独占文件 |
| --- | --- |
| api-runtime | `backend/app/api/**`、`backend/app/db.py`、`backend/app/services/projects.py`、`backend/app/services/locks.py`、`backend/app/errors.py`、`backend/app/main.py`、`contracts/api_contract.json`、`backend/tests/test_governance_api.py`、`backend/tests/test_contract_drift.py`、`backend/tests/test_runtime_concurrency.py`（可新建） |
| l2-rules | `backend/app/services/l2_engine.py`、`backend/app/models/l2.py`、`backend/app/services/governance.py`、`backend/app/models/governance.py`、`backend/tests/test_l2_pipeline.py`、`backend/tests/test_l2_governance.py`、`backend/tests/test_budget_ledger.py`（可新建） |
| l3-rules | `backend/app/services/l3_engine.py`、`backend/app/models/l3.py`、`backend/tests/test_l3_pipeline.py`、`backend/tests/test_l3_governance.py` |
| l1-rules | `backend/app/services/l1_engine.py`、`backend/app/models/l1.py`、`backend/tests/test_l1_pipeline.py`、`backend/tests/test_l1_revision.py` |
| frontend | `frontend_v2/**`（含 `src/api/*`、`src/views/*`、`src/components/*`、`src/state/*`、`src/styles/*`） |
| e2e | `backend/tests/test_e2e_api.py` |

通用只读：`docs/*`、`contracts/api_contract.json`（除 api-runtime）、`backend/app/services/governance.py`（除 l2-rules）。`backend/app/models/governance.py` 归 l2-rules；api-runtime 只调用其模型。

## 3. 规则与验收测试分配（每条规则至少一个测试名或 docstring 含规则编号）

- **l1-rules（REV-01/02/03）**：人类原始修订要求原样进受控改案单与冻结快照修订记录；只改 `affected_req_ids` 内标题/描述/验收标准，越界（改编号/模块/资产/结构/切片划分，或需新增需求）必须拒绝并保持原状态；真实写入新冻结包、仅递增一次小版本 `v1.x`、失败无新版本/无孤儿快照、未实际变更不升版；改写提示词须把原始要求原样传给 L1 模型（不得被总结/截断覆盖）。核实现有 `apply_controlled_revision` 路径与测试（`test_l1_pipeline.py` 已有部分），补 `test_l1_revision.py`。
- **l2-rules（REV-04/05/06/07/08、TWK-01/02/03/06、HUM-02/03/05/07 切片侧、ST-02/03/05/07、BUD-01..08、CON-03/05）**：任务重派生（新 spec_version/修订记录/需求摘要不截断/未受影响节点保留）、波次任务包携带来源版本、验收场景随新版重生成且只用当前版本需求与验收口径、换版原子性（失败保持原版本/任务/场景/未决案件可安全重试）、计划批准绑定 spec_version/fingerprint、切片检验只对待检当前候选且决定绑定 snapshot 版本指纹、退回必填意见、微调单绑定原始要求/快照版本/目标工种/资产/写域、Scope Guard 校验资产/工种确属当前切片并拒绝越界/未知范围/超预算、微调提示词保留人工原始要求与原验收条款+新增覆盖条款、预算台账/安全点询问/一次授权/再次询问新理由/合并决策/真实选择/如实累计。全部补带编号测试并修实现。
- **l3-rules（HUM-01/02/03/04/06/07/08、TWK-04/05/07/08、ST-01/04/06/08、CON-02/04/05/06/07/08、REV-05 L3 侧）**：人工复核严格模式默认关闭、批准绑定候选版本+指纹、仅待审状态可拍板、停留待审候选持久保存可预览、全部必需候选获批且自动校验通过后自动合流一次、封版绑定 artifact_version+workspace_fingerprint+evidence_digest+spec_version 且要求当前终验报告、人工决定独立追加记录且不被模型冒充、重启后待审/候选/决定保留、候选缺失损坏版本不匹配必须显式失败；微调只调用并修改目标工种/仅目标资产/写域内文件，非目标工种任务版本/成本/文件不变，产物无实质变化不算成功，微调单持久入队、一次性生效、完成失效；状态职责分离、合法状态动作、批准绑定候选、过期传播、终验封版前置完整当前候选、中断后状态可解释；实现 `apply_recovery_action/get_task_candidate/check_task_candidate` 与 jobs 记录；事务合流原子/跨层一次提交/幂等（基于 client_request_id）/冲突拒绝旧副本/异常恢复保留最后完整版本/故障隔离。补带编号测试。
- **api-runtime（CON-01/02/03/06/07/08 + 新路由）**：新增 2.1 的 6 条路由+契约+OpenAPI；`/governance/decisions`、`/governance/jobs` 返回真实持久化数据；`/governance/impact` 调用 `compute_impact_preview`；单写者锁（多实例/多进程不能同时写同一项目、锁含 owner pid/host/heartbeat、启动时对账把无执行者的 running 作业标为 interrupted 与恢复标记）；作业记录 API 与 start_job/finish_job 语义；幂等重试同一 client_request_id；冲突 expected_revision → 错误不写状态；异常恢复后已有决策/草稿不丢、其他项目不受阻塞。补 `test_governance_api.py`、`test_runtime_concurrency.py`，并跑 `test_contract_drift.py`。
- **frontend**：按 2.1 更新 `src/api/contract.ts`、`types.ts`（对齐后端 governance 模型字段：HumanDecision/JobRecord/RecoveryInfo/BudgetLedger/BudgetContext/AdjudicationOption 新字段 keeps/loses/requires_reacceptance/projected_total_minutes/new_authorized_minutes/new_unlimited/workaround_mode/AdjudicationCase 新字段 budget/budget_scope/merged_node_ids 等/TaskCandidateResponse/CandidateCheckRequest/CandidateCheckResponse/ImpactPreview）、`client.ts`；界面入口（保持旧版 1:1 DOM/类名/文案风格）：L2 治理/裁决面板展示预算五数（原预算/授权总额/实际/剩余预计/预计总耗/超期）与选项 keeps/loses/预计总耗/新增授权；人工决定与作业记录列表（读新接口）；L3 恢复提示与恢复动作按钮（reverify/rerun）、候选版本/指纹与待审标记展示；重跑/回滚/微调/改案/切片退回前展示影响范围预览（调 `/governance/impact` 后确认）；不改任何后端文件。构建验证：`frontend_v2\node_modules\.bin\tsc.cmd --noEmit` 与 `node_modules\.bin\vite.cmd build`（`cd frontend_v2`）。
- **e2e**：在 `backend/tests/test_e2e_api.py` 扩展示例（mock 模式）覆盖：受控改案 REV 闭环、裁决 A/E 预算授权闭环、微调工单闭环、人工复核/退回/恢复、影响预览、decisions/jobs 可查；保持现有 78 测试通过。

## 4. 命令与环境

- 工作根：`D:\SE2`；后端 Python：`D:\SE2\backend\.venv\Scripts\python.exe`；pytest 工作目录 `D:\SE2\backend`（`..\.\.venv\Scripts\python.exe -m pytest tests/test_xxx.py -q`，实际在 backend 目录用 `.\.venv\Scripts\python.exe -m pytest tests/... -q`）。
- 全量测试基线：78 passed（`cd backend; .\.venv\Scripts\python.exe -m pytest -q`，约 85s）。Playwright/Edge 硬门在 test_e2e_api 内。
- 前端：`cd frontend_v2; node_modules\.bin\tsc.cmd --noEmit; node_modules\.bin\vite.cmd build`（无 pnpm 命令，用 node_modules 下的可执行）。
- PowerShell 输出中文易乱码：读文件用 read 工具或 python `io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')`。
- 不提交 git；不删除用户文件；不修改 docs/PRODUCT_PLAN.md、docs/ENGINEERING_BASELINE.md。
- 最终报告：改了哪些文件、每条分配规则对应的测试名与结果、未完成/阻塞/需要别人配合的改动清单。

## 5. 交接记录（2026-12-31，冻结切片契约与确定性验收回路）

> 状态：已实现并由 l2-rules / l3-rules 分别验证；用户要求停止后续测试并推送，本记录供下一位开发者续接。

### 5.1 本次落地

- **L2 冻结 `slice_contract`**（`backend/app/services/l2_engine.py`、`backend/app/models/l2.py`）：波次任务包携带 `slice_contract`，字段包括 `contract_version`、`digest`、`group_id`、`spec_version`、`revision_id`、`frozen_at`、`audio_assets`、`copy_keys`、`numeric_constants`、`file_assets`、`acceptance_clauses`；仅引用本切片需求/任务文本的文案键进入 `copy_keys`，全局 `ui_hints` 不泄漏。`build_wave_task_package` 同时携带 `source_revision_id`。
- **L3 契约驱动生产与验收**（`backend/app/services/l3_engine.py`、`backend/app/models/l3.py`）：
  - 新增冻结契约读取/校验 `_resolve_slice_contract`：校验 digest/group/spec/revision，不一致报 `SLICE_CONTRACT_MISMATCH`；缺失时回退到从 pkg + asset_manifest 推导。
  - 所有工种生产提示与独立 QA 提示注入同一份冻结契约（含编号验收条款）。
  - 结构化 QA 缺陷 `QADefectItem(file, requirement_id, severity, evidence)` 与按文件到责任任务的归因；未被点到文件的工种保持原版本/批准/成本不动。
  - 确定性切片门：`copy_keys`、`audio_registry`、`svg_registry`、`file_assets`、`numeric_consistency`、`entry_loadable` + `js_syntax`；命名类问题生成修复清单并自动兜底，不直接升人工裁决。
  - `_mock_core_game_js` 的 `playSfx` ID 改为从冻结契约 `audio_assets` 动态取；`_planned_audio_paths` 在任务 `asset_ids` 与契约无交集时回退为契约全集。
- **测试**：`backend/tests/test_l2_contract_freeze.py`（新增 5 条）、`test_l2_pipeline.py`、`test_l2_governance.py`、`test_budget_ledger.py`、`test_l3_pipeline.py`、`test_l3_governance.py`、`test_e2e_api.py` 更新/扩充。

### 5.2 已验证结果（截至停止测试前）

- `test_l2_pipeline.py + test_l2_governance.py + test_budget_ledger.py + test_l2_contract_freeze.py`：44 passed。
- `test_l3_pipeline.py + test_l3_governance.py`：62 passed。
- `test_e2e_api.py`：20 passed。
- 全量套件在修复前最后一次为 210 passed / 15 failed（15 个失败均为 mock 未登记音频 ID 导致，已由本次修复覆盖）；用户要求停止测试后**未再完整重跑全量**，下一位开发者应先跑 `cd backend; .\.venv\Scripts\python.exe -m pytest -q` 复核。

### 5.3 服务与项目状态

- 后端已重启加载本次代码，监听 `127.0.0.1:8000`，健康检查 `ok`。
- 项目 `proj_730861034f` 当前进度 52.5%，L2 `AWAITING_ADJUDICATION`、L3 `BLOCKED`，待人工裁决案件 `adj_765d17fd`（L3 熔断）。需用户在界面硬刷新后拍板（先点选方案卡片，再点采纳；建议先选 A）。

### 5.4 遗留/后续

- 全量测试需在续接环境重跑一次确认。
- `record_decision/invalidate_decisions` 与 `save_l2` 仍是分开的数据库写，跨表事务仅由 `save_l2_l3_transaction` 保证 L2/L3 原子提交。
- `/governance/impact` 建议调用方传入 `decisions=projects.list_decisions(project_id)`，未传时从 l2 的 `slice_inspections/adjudication_cases/revisions` 推导失效决定。
- 项目 `proj_c044c2e33b` 曾被浏览器删除，`.data/history` 与 `.data/l3_candidates` 仍有残留，是否恢复待用户确认。
- 运行日志 `backend/studio-*.log` 与 `.data/` 为本地产物，不入库。

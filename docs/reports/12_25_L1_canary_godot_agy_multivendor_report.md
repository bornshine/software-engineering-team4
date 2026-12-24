# L1 Canary（2 组真 API Godot）实测报告（2026-12-25）

- **档位**：**L1 Canary（真 API 2 组切片：`TG-BOOTSTRAP-TECH,TG-M01`）**，**非 L2 全链 `RELEASED`**（其余 7 组未跑完，游戏尚未到发布终检）。
- **结论**：**CANARY PASS（退出码 `0`，耗时 `18m10s`，用波 `2 / 6`）**。
  - `TG-BOOTSTRAP-TECH`（`TECH-001`）：`MERGED` + `MILESTONE_ACTIVE`（`TG-BOOTSTRAP-TECH-M0`）
  - `TG-M01`（`SYS-001`）：**首版一次通过**，`MERGED` + `MILESTONE_ACTIVE`（`TG-M01-M1`）
- **基线提交**：`origin/new-SE@aa9d363`（含 `58a14cb` → `235991a` → `61eb891` → `42207c9` → `379a7c5` → `ab56c54` → `ded2b40` → `67dc563` → `aa9d363` 全系列修复）。
- **引擎**：本机真实 Godot 4.7.2 无头控制台引擎（`Godot_v4.7.2-stable_win64_console.exe`，`4.7.2.stable.official.ed1daf0bf`）。

## 一、模型池配置（零硬编码，动态导出 `--model-claims`）

本次因 `opencode-go` 网关触发周限额（HTTP 429），全程采用 `tools/export_model_claims.py` / `ModelPoolStore.export_role_claims()` 导出的跨厂商多模型 `agy-cli` 池（Google + Anthropic 双厂商异构，生产与独立 QA 严格分离）：

| 角色槽位 | 适配器 / 运行时 | 模型 | 厂商 |
|---|---|---|---|
| `orch::ROLE_DAG_ARCHITECT` | `cli` / `agy-cli` | `gemini-helium-high` | Google |
| `orch::ROLE_QA_INTEG` | `cli` / `agy-cli` | `claude-sonnet-5-5-high` | Anthropic |
| `exec::producer:system` | `cli` / `agy-cli` | `gemini-helium-high` | Google |
| `exec::reviewer:system` | `cli` / `agy-cli` | `claude-sonnet-5-5-medium` | Anthropic |
| `exec::producer:narrative` | `cli` / `agy-cli` | `claude-sonnet-5-5-medium` | Anthropic |
| `exec::reviewer:narrative` | `cli` / `agy-cli` | `gemini-helium-medium` | Google |
| `exec::producer:art` / `audio` | `cli` / `agy-cli` | `claude-sonnet-5-5-low` | Anthropic |
| `exec::reviewer:art` | `cli` / `agy-cli` | `gemini-4-carbon-medium` | Google |
| `exec::reviewer:audio` | `cli` / `agy-cli` | `gemini-helium-medium` | Google |
| `exec::dispatch` | `cli` / `agy-cli` | `claude-sonnet-5-5-low` | Anthropic |
| `exec::merge` | `cli` / `agy-cli` | `gemini-4-carbon-medium` | Google |
| `exec::total_qa` | `cli` / `agy-cli` | `claude-sonnet-5-5-high` | Anthropic |

## 二、复用前置真 API 产物

- **L1 冻结 Handoff**（基于 `379a7c5` 真 API 跑通，耗时 `4m28s`，Step 4 `passed=True, fuse=False, issues=0`，零豁免）：`one-click-door-godot` / `v1.0.0`，规范摘要 `2a8b8865e0ac20df`。
- **L2 冻结计划与 G2 批准场景**（基于 `ded2b40` 真 API 建图与场景编写，`arch source=llm_repaired, fallback_reason=None`）：
  - `published plan`: `d28450dcef064dfb`（9 组，含 `TG-BOOTSTRAP-TECH`、`TG-M01..TG-M07`、`TG-INTEG-RUNTIME`，`pilot=True`）；
  - G2 批准场景清单：`06abda6e71995d99`（覆盖 `SYS-001/002/003`）；
  - 接缝检查点：`XINTEG-STATIC-01`（9 组全覆盖）+ `XINTEG-STATIC-PREVIEW`（入口预览）。

## 三、本轮实测核心结果

| 组 / 任务 | 轮次与用量 | 真实引擎 & QA 复验 | 总合流提交 / 树 | 最终状态 |
|---|---|---|---|---|
| `TG-BOOTSTRAP-TECH` / `TECH-001` | v1 独立 QA 打回 → v2 修复通过（12 calls） | Godot 4.7.2 无头导入 + 单测 PASS；L1 PASS；L2 独立 QA（`claude-sonnet-5-5-high`, `mode=real`）PASS | commit `3df644b69e68` / tree `2f7460a5dc3e` | `MERGED` → `MILESTONE_ACTIVE`（`TG-BOOTSTRAP-TECH-M0`） |
| `TG-M01` / `SYS-001` | **v1 首版一次通过**（3 calls，0 错误） | Godot 4.7.2 无头真实场景回放 PASS；`INTEG.BUILD.SMOKE` PASS；17 项合流核验（含全部 8 项 `V6.XINTEG.*`）PASS；L2 独立 QA（`claude-sonnet-5-5-high`, `mode=real`）PASS | commit `02d68020d06e` / tree `506bab749b7e` | `MERGED` → `MILESTONE_ACTIVE`（`TG-M01-M1`） |
| `TG-M04` / `SYS-002`（同波第二切片，非本次 Canary 目标） | v1、v2 达修复轮次上限（4 calls） | 连续 2 次同错误指纹触发收敛硬闸（`block_id=4c880bb1-db82-47cd-8eb9-cb05f630ba0e`） | 未合流 | `WAITING_DISPOSITION`（挂起待人工裁决） |

### 关键 P0 修复实证（`aa9d363`）

- 此前在 `67dc563` 试跑中，`orchestrator/architecture_planner.py:_clean_text()` 截断文本时将 `ST_DOOR_PROGRESS` 切半成 `ST_DOOR_PR`，导致已 100% 通过 Godot 真实回放和独立 QA 的 `TG-M01` 连续 6 次被 `V6.XINTEG.XINTEG-CORE-BEAT.4` 误拒。
- `aa9d363` 同时修复源头截断边界并在 `execution_plane/total_adapter.py:filter_truncated_symbols()` 中仅过滤作为已声明契约符号严格前缀的截断残片（保留真正缺失符号如 `EVT_MISSING_TEST` 的 `FAIL` 门禁）。
- 本轮在直接复用带旧截断文本的冻结计划 `d28450dcef064dfb` 下实证：`V6.XINTEG.XINTEG-CORE-BEAT.4` 输出 `PASS`，完整核验了 `EVT_DOOR_OPEN_REQUESTED`、`EVT_GAME_WON`、`ST_GAME_STATE`、`ST_INPUT_CONSUMED` 全部 4 个真实契约符号并过滤了截断残片 `ST_DOOR_PR`。

## 四、本轮前后已验证 L0 门禁

- 历史技术债批次 1 + 批次 2 全量门禁（`235991a`）：`python tools/test_gate.py full --jobs 8` **138/138 模块 / 1,329 用例全绿（281.61s）** + 前端 `ui_truth_frontend` / `arch_viz_frontend (641 checks)` 全绿。
- `aa9d363` 提交前定向回归（`test_tech_debt_hardening`、`test_v6_architecture`、`test_v6_delegation_adapter`、`test_a0a_seam_governance`、`test_decoupled_architecture`）：**68/68 OK（80.316s，skipped=1）**。

## 五、遗留项与下一步

1. **推进 L2 全链至 `RELEASED`**：需针对 `TG-M04`（`SYS-002`）收敛硬闸排查其真实 Godot 场景失败原因，放开其余 7 组并跑通 `TG-INTEG-RUNTIME` + `QA-FINAL` + 真实入口验收。
2. **大文件分批拆分（Batch 3 & Batch 4）**：`execution_plane/service.py` / `total_merger.py` 与 `orchestrator/engine.py` / `descoping.py` 在 Canary 绿灯后可择机启动。
3. **产品通用性清理**：放开 `ModelPoolStore` 默认多厂商发现与原生 `google`/`anthropic` QA 端点，清掉遗留免费占位模型名。

## 六、本机隔离证据路径（不入库）

- 运行目录：`%TEMP%\se_canary_aa9d363\run`（含 `real\exec\execution.sqlite3`、`real\orch\one-click-door-godot\e1_e8_state.json`）
- 模型池声明文件：`%TEMP%\se_canary_agy_multivendor\claims.json`
- L1 Handoff：`%TEMP%\se_canary_379a7c5_clean\run\l1\handoff\one-click-door-godot\v1.0.0`

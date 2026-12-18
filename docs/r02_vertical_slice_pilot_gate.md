# R-02：垂直切片（pilot profile）与扩面闸门

> 对应评审项：v6.4 雷点④「没有最小可玩子图的可执行退出标准与扩面闸门」。
> 实现位置：`orchestrator/pilot_profile.py`（纯函数）+ `architecture_planner.py` / `e1_planner.py` /
> `topology.py` 的投影 + `engine.py` 的派发授权门。测试：`tests/test_r02_vertical_slice.py`。

## 1. 解决的问题

此前架构计划只有模块、任务、XINTEG 联调检查点：`QA-FINAL` 等待联调、但**没有任何机制要求"先做最小闭环、验收通过后再扩面"**。
`orchestrator/engine.py` 的 `dispatch_ready_groups()` 只要某组依赖满足、预算允许就派发；一个包含多个模块的大计划会
同时把全部生产组放出去。本改动把"垂直切片"做成**计划里可校验的数据 + 派发入口上的硬闸门**：

1. 计划必须明确一条跨模块交互路径、其任务依赖闭包、切片交付清单、预算与退出标准；
2. E1 计划把切片边界编译到组/任务 ID 集合；
3. 正常派发入口在切片验收通过前**不给任何扩面组发授权**，并返回明确 stop reason；
4. 切片失败、待审批、超预算、退出标准未满足 → 继续阻断（不会因 UI 隐藏而绕过）；
5. 切片通过后，扩面组按既有依赖/预算/CPM 规则自然释放。

## 2. 数据契约：架构计划 `pilot_profile`（`pilot-profile/v1`）

位于架构计划（`arch-plan/v1`）顶层 `pilot_profile`，不侵入 `modules/tasks/xintegr` 既有字段：

| 字段 | 说明 |
| --- | --- |
| `schema_version` | `"pilot-profile/v1"` |
| `enabled` | 恒为 `true`；LLM 声明 `false` 会被判 `E_PILOT_DISABLED`（关闭闸门只能由运维配置 `pilot_gate=off`） |
| `pilot_id` / `title` / `goal` | 切片标识与目标 |
| `modules` | 切片模块 ID（跨模块路径上的至少 2 个模块） |
| `task_ids` | 切片任务集合，**必须覆盖切片全部模块的全部任务且对生产依赖闭包**（外部前置如 `TECH-001` 放 `external_task_ids`） |
| `external_task_ids` | 闭包外前置（不在切片内，但未完成会阻断切片验收） |
| `interaction_path` | `{xintegr_ids, modules, task_ids, steps:[{step, task_id, module_id, role, ...}]}`；`task_ids` 是 XINTEG 触发任务，`steps` 额外包含为闭包补入的前置任务 |
| `deliverables` | 切片交付清单（每模块一项：`id/title/module_id/task_ids/xintegr_ids/acceptance`） |
| `budget` | `max_tasks` / `max_groups` / `max_hours` / `max_failed_attempts` |
| `exit_criteria` | `require_groups_active` / `require_tasks_succeeded` / `require_xintegr_succeeded` / `require_deliverables_complete` + `checks`（如外部前置 `EC-SLICE-PREREQ`，可追加 `groups_active` / `tasks_succeeded` / `xintegr_succeeded` / `deliverables_complete` 检查项） |
| `policy` | `enforcement` 必须 `"gate"`、`release` 必须 `"after_pilot_passed"`、`blocked_status` 默认 `"waiting_pilot"` |
| `derived_from` | 推导来源：`strategy`（`xintegr_path_closure` / `dependency_closure_fallback` / `llm_declared`）、`xintegr`、`module_count`、`task_count` |

### 2.1 确定性基线（`deterministic_plan`）

总是附带合法 profile：从 XINTEG 中选"触发任务覆盖 ≥2 个模块"的一条路径（优先跨 GDD / 任务数更少的路径），
取触发任务的模块，向上补齐生产依赖闭包，得到切片模块与任务；`TECH-001` 等闭包外前置进入 `external_task_ids`；
默认预算 = 切片任务数 / 切片模块数 / `ceil(Σ预估工时 × 1.25)`（无估时按 8h/任务）/ `max_failed_attempts=1`；
退出标准为四项必过 + 外部前置检查；默认无跨模块 XINTEG 时退化为单模块兜底并在 `derived_from.strategy` 标注。

### 2.2 LLM 路径（`validate_and_normalize`）

- LLM 未声明 `pilot_profile` → 自动按 XINTEG 推导默认切片，只记 `W_PILOT_PROFILE_DERIVED` 警告（不判失败）；
- 声明了但引用未知任务/模块、非依赖闭包、交付清单缺失/未覆盖切片任务、预算字段非法或小于切片实际规模、
  弱化退出标准（关闭 `require_*`、去掉 `require_xintegr_succeeded`、`checks` 自相矛盾）、
  试图把 `policy.enforcement` 改成非 `gate` / `release` 改成非 `after_pilot_passed`、`enabled=false`
  → `E_PILOT_*` 错误，进入既有"修复轮 → 确定性回退"通道；回退后的确定性基线自带合法 profile；
- 提示词与输出 schema 示例已同步（`_ARCH_SYSTEM_PROMPT` 第 10 条、`_arch_output_schema_text`、`build_arch_prompts`）。

主要错误码：`E_PILOT_TYPE`、`E_PILOT_SCHEMA`、`E_PILOT_DISABLED`、`E_PILOT_EMPTY`、`E_PILOT_MODULES`、
`E_PILOT_MODULES_UNKNOWN`、`E_PILOT_MODULE_COVERAGE`、`E_PILOT_TASKS`、`E_PILOT_TASK_UNKNOWN`、
`E_PILOT_TASK_SCOPE`、`E_PILOT_TASK_COVERAGE`、`E_PILOT_CLOSURE`、`E_PILOT_DELIVERABLES`、
`E_PILOT_BUDGET*`、`E_PILOT_EXIT_CRITERIA*`、`E_PILOT_POLICY`、`E_PILOT_PATH`、`E_PILOT_XINTEG`。

## 3. E1 编译：`plan["pilot"]`（`pilot/v1`）

`e1_planner.build_e1_plan(..., pilot_gate="auto")` 在 `architecture_used` 且 profile 非空时写顶层 `plan["pilot"]`：

```json
{
  "schema_version": "pilot/v1",
  "pilot_id": "PILOT-M01-M02",
  "enforcement": "gate",
  "pilot_module_ids": ["M01", "M02"],
  "pilot_group_ids": ["TG-M01", "TG-M02"],
  "expansion_group_ids": ["TG-M03", "TG-M04"],
  "pilot_task_ids": ["SYS-001", "NAR-001", "ART-001", "AUD-001"],
  "external_task_ids": ["TECH-001"],
  "xintegr_ids": ["XINTEG-M01-M02"],
  "deliverable_ids": ["D-M01", "D-M02"],
  "policy": {"release": "after_pilot_passed", "on_failure": "block_expansion", "blocked_status": "waiting_pilot"}
}
```

- 切片组 = `architecture_module_id` 属于 `profile.modules`（或任务集与 `pilot_task_ids` 有交集）的生产组；其余生产组为扩面组；`bootstrap` 组永远不是扩面组；
- **不修改 E1 group entry**（不新增键）：执行层 manifest 哈希/legacy 授权校验保持逐字节兼容；
- 旧/模板 E1 计划（无 `architecture` 或 profile 为空/无生产组命中）不写 `plan["pilot"]`，行为与改动前完全一致；
- `pilot_gate="off"` 时仍记录切片边界，但 `enforcement="off"`，闸门评估为 `pilot_gate_disabled`（可观测、不阻断）。

## 4. 派发授权门（核心）

位置：`orchestrator/engine.py` → `OrchestratorEngine.dispatch_ready_groups()`（G1 自动派发 `step()` 与手动 `action=dispatch`
都走这里）。流程：

1. 进入候选循环前，用当前 state/session 计算 `_pilot_gate_snapshot()`（复用 `evaluate_pilot_gate`）；
2. 若 `allowed=False`，其 `blocked_groups`（=全部扩面组）被跳过：**不加入候选、不写 dispatched、不发 `E1_PACKAGE` 事件、不占预算**；
3. 切片组自身仍可按既有依赖/预算/CPM 规则正常派发（失败后也可经同一入口重派返工；扩面组同时仍被锁）；
4. 已落盘的待发事件（`pending_gids`）先于闸门重送（授权在阻断前已产生，不能把在途工作饿死）；
5. 返回体新增（仅当闸门存在且未放行时）：`status`、`reason`、`blocked_groups`、`pilot_gate`；
   既有 `dispatched_groups` / `budget_limited` / `paused` 字段语义不变；
6. 门是**派发前授权门**，不是 UI 过滤：绕过 UI 直接调用 `dispatch_ready_groups(project_id, group_id="TG-M03")` 同样返回空派发与阻断状态。

### 4.1 状态机（`evaluate_pilot_gate`，判定顺序先命中先返回）

| 顺序 | status | 含义 | 扩面授权 |
| --- | --- | --- | --- |
| 0 | `pilot_gate_disabled` | 无 profile / 无切片组 / 运维 `pilot_gate=off` / `enforcement != gate` | 放行（旧行为） |
| 1 | `pilot_budget_exceeded` | 切片超预算：任务数/组数/累计工时（含重试）/失败重试次数 | 阻断（最优先，切片通过后超预算也会收回授权） |
| 2 | `pilot_failed` | 任一切片组 `TECH_REJECTED`/失败，或切片任务 `FAILED` | 阻断 |
| 3 | `pilot_pending_approval` | 切片组处于待人工审批/验收态（如 `TECH_ACCEPTED` 尚未转 `MILESTONE_ACTIVE`） | 阻断 |
| 4 | `waiting_pilot` | 切片组尚未全部 `MILESTONE_ACTIVE` | 阻断 |
| 5 | `pilot_exit_criteria_unmet` | 退出标准未满足：任务未全部 `SUCCEEDED`（或带豁免的 `SKIPPED`）、路径 XINTEG 未 `SUCCEEDED`、交付清单未完成、外部前置未完成、自定义 `checks` 未过 | 阻断 |
| 6 | `pilot_passed` | 以上全部满足；`passed=true` | 放行：扩面组按既有依赖/预算/CPM 释放 |

- 失败/待审批不会自动"退回"切片，而是保持阻断，直到切片被重派返工并通过，或人工通过 G2 等既有流程介入；
- 仅 `status ∈ {pilot_passed, pilot_gate_disabled}` 时 `allowed=true`；其余状态 `blocked_groups=全部扩面组`；
- 纯状态机可由 `evaluate_pilot_gate(...)` 直接单测，不依赖数据库/引擎。

### 4.2 配置与策略

- `orchestrator_runtime.yaml` → `dag_architect.pilot_gate: auto`（默认，也可写在 `architecture.pilot_gate`，旧别名兼容）；
- 取值：`auto`（或未设置）= 新架构计划一律带 profile 且闸门开启；`off`/`false`/`0`/`disabled`/`none` = 保留切片数据但不阻断派发；
- LLM/计划不能自行关闭闸门：`enabled=false`、`policy.enforcement != gate`、`release != after_pilot_passed` 均为校验错误/禁用态；
- 旧项目（无 profile / 无 `plan["pilot"]`）始终走 `pilot_gate_disabled` 旧行为。

### 4.3 读 API 与拓扑投影

- `OrchestratorEngine.get_pilot_gate(project_id)`：只读返回 `evaluate_pilot_gate` 快照（含 `status/reason/reasons/budget/checks/gate` 等）；
- `topology["architecture"]["pilot"]`（`pilot-view/v1`，仅当 E1 计划有 `plan["pilot"]` 时出现）：`pilot_id/status/phase/allowed/passed/reason/reasons/pilot_module_ids/pilot_group_ids/expansion_group_ids/blocked_groups/pilot_task_ids/expansion_task_ids/interaction_path/deliverables/budget/exit_criteria/gate`；
- 带切片时，`topology["groups"][]` 与 `topology["architecture"]["modules"][]` 追加 `pilot_role ∈ {bootstrap, pilot, expansion}` 与 `pilot: bool`；`topology["architecture"]["modules"][].group_ids` 可用于前端 badge；
- **旧计划/无 profile 计划不追加任何键**，`architecture` 视图保持改动前的精确键集合（既有精确键断言测试通过）；
- 前端 badge 本轮未改（可选），API 字段已可供后续接入。

## 5. 验证

新增确定性夹具测试 `tests/test_r02_vertical_slice.py`（11 项，全部本地/确定性，无真实外部调用）：

- `PilotProfilePlanTests`：确定性计划 profile 结构与闭包/交付/预算/退出标准；LLM 声明被校验（闭包注入 `SYS-001→NAR-002` →
  `E_PILOT_CLOSURE` + `E_PILOT_MODULE_COVERAGE`、超预算/弱化退出标准/越界任务被拒）；LLM 路径可接受/修复/回退且保留 profile；
  `evaluate_pilot_gate` 纯状态机（waiting→pending→failed→exit unmet→passed→budget、bootstrap 豁免）；
- `PilotGateDispatchTests`：拒绝切片阻断扩面 + 仅重派切片返工；待审批/退出标准未满足持续阻断；超预算收回授权；任务失败阻断；
- `PilotGateEndToEndTests`：真实引擎计划→派发切片→产物交付验收→`TECH_ACCEPTED`→`MILESTONE_ACTIVE`（G2）→XINTEG 通过→
  扩面组按依赖释放→`G2` milestone 激活/项目推进不受影响；
- `PilotGateCompatibilityTests`：`pilot_gate=off` 关闭闸门但保留 profile 数据；无架构 profile 的旧项目 E1 布局/派发不变。

运行结果（worktree 基线 `48f94df` + 本提交）：

```text
python -m unittest tests.test_r02_vertical_slice
Ran 11 tests in ~33s  OK

# 回归（新增测试之外）
tests.test_v6_architecture + tests.test_decoupled_architecture                            OK
tests.test_viz_topology                                                                    OK（16 项，2 skipped）
tests.test_architecture_ui_and_model_roles + test_arch_ordering + test_e12_sender
  + test_engine_descoping_flow + test_fix412_g3                                            OK（39 项）
tests.test_new_se_execution_contract + test_fix412_g1/g2/g4 + test_execution_pilot
  + test_descoping（在 tests/ 目录下执行）                                                  OK（76 项）
test_mock_e2e_flow + test_orchestrator_execution_bridge + test_v63_selective_rework        OK（19 项）
```

## 6. 兼容性与残余边界

- **不改** `arch-plan/v1` / `e1-plan/v3` 既有字段语义：新增只在顶层 `pilot_profile` / `pilot`；E1 group entry 零改动 → 执行层 manifest 哈希、legacy 授权、XINTEG/QA-FINAL 依赖均不变；
- 旧测试/旧项目无 profile 时 E1 计划、`topology` 视图、派发返回值与改动前一致（仅当 E1 计划有切片时多返回 `status/reason/blocked_groups/pilot_gate`）；
- **闸门位于正常派发入口**；G2 人工审批/手动 `activate_milestone` 属于显式人工授权路径，不归本闸门管控（运维/人工可以强制推进）；
- 切片边界按"架构模块 ↔ E1 生产组"映射推导；若调用方使用自定义 E1 模板（不走架构模块编译）或切片模块未映射到任何生产组，则不生成 `plan["pilot"]`，退化为旧行为（可观测：`get_pilot_gate` 返回 `pilot_gate_disabled`）；
- 预算按任务估时 `estimate_hours × (1 + attempts_failed)` 计（含重试），无估时默认 8h/任务；预算超限在切片完成后同样会收回扩面授权，需人工调预算/减重后重评；
- 任一切片任务 `FAILED` 即 `pilot_failed`；任务 `SKIPPED` 仅在有 waiver 时视为通过（未豁免的跳过不满足退出标准）；
- 前端 badge 未实现（仅 API 字段）；`docs/v6_modular_orchestration_design.md` §5.4 仍为原设计描述，本文件为 R-02 的增补契约；
- 涉及文件：`orchestrator/pilot_profile.py`（新增）、`orchestrator/architecture_planner.py`、`orchestrator/e1_planner.py`、`orchestrator/engine.py`（仅派发门/`get_pilot_gate`/`_load_e1_e8_state` 传参）、`orchestrator/topology.py`、`orchestrator_runtime.yaml`、本文件、`tests/test_r02_vertical_slice.py`。

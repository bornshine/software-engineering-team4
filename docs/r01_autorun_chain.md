# R-01：跨组链式自动推进（`autorun_chain`）

状态：已实现（opt-in，单组 `autorun_group` 默认行为保持不变）。
实现位置：`execution_plane/server.py`（策略解析 `_autorun_chain_policy`、入口
`autorun_chain` / `_autorun_chain_impl`、HTTP 路由
`POST /api/projects/<project_id>/execution/autorun_chain`）。`execution_plane/service.py`
只在既有组快照上新增只读安全闸门投影 `paused` / `pause_reason` / `authorization_revoked`；
其余判断字段（`integration_owner`、`plan.groups[].can_dispatch`、`last_total_rejection`、
`delivery.status`、`mutable` 等）沿用既有快照，不新增写入语义。

## 1. 目标与非目标

目标：用一个显式入口，从第一个已就绪/已授权组开始，复用既有单组驱动
（`dispatch → claim → submit →（可选 approve）→ candidate → deliver → receive`）
连续推进下一个可推进组，直到整链到达允许终态或触发停因；每个停因都结构化返回，
链可在新的 `command_id` 下续跑。

非目标（明确不越界）：

- 不重写单组执行逻辑；`e843e4c` 的暂停/撤销闸门、幂等命令、写域、审计、
  自动审批授权全部原样复用。
- 不自动跨过 L2 人工抽检/激活门。`TECH_ACCEPTED` 必须等待人工
  `activate`；第二层自动激活属于 R-02/跨层工作，不在本改动内。
- 不自动审批 `PENDING_GOD`/`WAITING_DISPOSITION`，除非调用方在
  `autorun_chain(..., approve_pending=True)` 或配置中**显式**授权（与既有
  `_autorun_auto_approve` 语义一致，审计保留真实 `approval_source`）。
- 不新增后台定时器/守护进程：链式只在一次调用内推进；调用方用新
  `command_id` 重试即可恢复。
- 未新增前端按钮（可选，非 R-01 验收必需）。

## 2. 调用方式

Python（`StandaloneExecutionRuntime`）：

```python
res = rt.autorun_chain(
    project_id,
    max_groups=3,             # 单次调用最多开始驱动多少组（含失败/续跑组）
    max_errors=1,             # 累计错误熔断阈值；默认首个错误即停
    max_duration_sec=1800,    # 组间检查的时长预算；0 表示不限
    approve_pending=None,     # 默认不自动审批；显式 True/配置才开启
    allow_live=True,          # 与 autorun_group 相同：非本机/非 JSON 请求为 False
    max_workers=None,         # 透传给既有单组实现
    command_id="...",         # 可选；相同 (project_id, command_id) 重送回放首次结果
)
```

HTTP（`ExecutionHTTPServer`，与现有 `/execution/autorun` 同级）：

```
POST /api/projects/<project_id>/execution/autorun_chain
Content-Type: application/json
{"max_groups": 1, "max_errors": 1, "max_duration_sec": 1800,
 "approve_pending": false, "command_id": "..."}
```

`allow_live` 仅在「本机来源 + JSON 请求」时为 True（沿用 `is_local_operator`）。
策略配置读取顺序：显式参数 > `config["execution_autorun_chain"][key]` >
`config["execution_autorun_chain_<key>"]` > 数值项环境变量 > 默认值。
环境变量：`SE_EXEC_AUTORUN_CHAIN_MAX_GROUPS`、
`SE_EXEC_AUTORUN_CHAIN_MAX_ERRORS`、`SE_EXEC_AUTORUN_CHAIN_MAX_DURATION_SEC`。
非法值（非整数、`max_groups < 1`、`max_errors < 1`、负/NaN/Inf 时长、未知
owner、不支持的终态）抛 `OrchestratorError(code="ERR_SCHEMA_INVALID")`，
不静默放宽。

## 3. 并发与顺序

- 入口持有既有 `_autorun_project_lock(project_id)`；同一项目同一时刻只有
  一个链式/单组 autorun 驱动。每个组仍由 `_autorun_group_impl` 单驱动，
  因此一次只有一个组处于活动推进。
- 选择顺序：先续跑遗留的 `DELIVERED`（仅 `integration_owner=execution`
  且组可变时，重试总合流 `receive`），否则按计划顺序选第一个
  `can_dispatch=True` 且尚未派发的组。`can_dispatch` 由服务端根据依赖/激活、
  冻结、容量、归属等既有规则计算，链不自行放宽。
- 组终态以权威快照的 `delivery.status` 与 `last_total_rejection` 为准，
  不信任单组返回的 `delivered` 布尔（拒收时旧实现也返回 True）。

## 4. 策略（默认保守）

### 4.1 allowed_integration_owners（默认 `["execution", "orchestrator"]`）

- 不在列表中的 owner：在任何 dispatch/授权之前以 `unsupported_owner` 停住，
  `groups=[]`、`groups_driven=0`。
- `execution`：执行层拥有总合流器。组 `MILESTONE_ACTIVE` 后继续；自动
  receive 将 `DELIVERED → TECH_ACCEPTED → MILESTONE_ACTIVE`（或按配置停在
  `TECH_ACCEPTED` 等人工 `activate`）。若总合流后仍停在 `DELIVERED` 且无可重试
  空间，按 `error` 停，不空转。
- `orchestrator`：执行层不拥有 L2 总合流/激活。组交付到 `DELIVERED` 后以
  `waiting_activation` 停住；不调用 `activate`，不派发依赖其激活的下游组，
  不伪造“跨组闭环”。若该组此前已由 L2 激活为 `MILESTONE_ACTIVE`，可继续推进
  下一个已就绪组。

### 4.2 terminal_statuses（默认各 owner 仅 `["MILESTONE_ACTIVE"]`）

- 只有 `delivery.status` 落在当前 owner 的允许终态集合，才视为“可继续的终态”。
- 白名单只接受 `MILESTONE_ACTIVE`；`TECH_ACCEPTED`、`DELIVERED` 仍处于人工
  激活门 / L2 交接边界，`TECH_REJECTED` 是失败终态，均**不可**配置为终态
  （配置即 `ERR_SCHEMA_INVALID`）。
- 只配置某一个 owner 时，另一个 owner 保留默认保守值（不因缺省而放宽）。

### 4.3 停因

`status` 与 `stopped_reason` 取同一值；完成时二者均为 `completed`。

| 停因 | 触发条件 |
| --- | --- |
| `completed` | 所有计划组都到达允许终态（含本次未驱动任何组的重试）。 |
| `waiting_manual_approval` | 某组存在 `PENDING_GOD` 或阻塞性 `WAITING_DISPOSITION` 子项；链停，不审批、不派发后续组。 |
| `waiting_activation` | 某组 `TECH_ACCEPTED` 等待人工 `activate`；或 `integration_owner=orchestrator` 时组已 `DELIVERED` 交接到 L2。不自动过激活门。 |
| `tech_rejected` | 总合流退回 `TECH_REJECTED`（`delivery` 被清空、子项 `REJECTED_BY_GOD`，拒收事实见 `groups[].rejection` 与 `last_total_rejection`）；立即熔断，不自动返工/审批/重派。 |
| `paused` | 项目被 `PAUSE`（`paused_by_orchestrator`）；每次驱动前（含组间）检查。 |
| `authorization_revoked` | 项目授权被 `REVOKE_SPEC`；立即停止，不自动重新授权/派发。 |
| `max_groups_exceeded` | 还有可推进组，但本次 `groups_driven >= max_groups`。 |
| `budget_exhausted` | 还有可推进组，但已到 `max_duration_sec` 时长预算。 |
| `error` | 某组 dispatch/claims/submit/deliver/receive 抛错、未完成交付且无明确人工门、累计错误达到 `max_errors`、或链自身异常；结构化 `errors` 给出 `action/error_code/message/group_id`。 |
| `dependency_blocked` | 没有可继续的已就绪组（依赖未解锁、冻结、容量/归属受阻、计划为空等），且没有错误组；`stop_detail` 列出剩余组及 blockers。 |
| `unsupported_owner` | 当前 `integration_owner` 不在 `allowed_integration_owners`。 |
| `terminal_status_not_allowed` | 组已 `MILESTONE_ACTIVE` 但策略未允许该终态（正常默认配置不会出现）。 |

优先级：暂停/撤销/owner 校验最先；随后按计划顺序预检已派发组，命中
`TECH_REJECTED` / 人工门 / 激活门 / 不允许终态即停；再选下一组并检查组数/时长
预算。

### 4.4 预算与熔断

- `max_groups`（默认 3）：单次调用开始驱动的组数上限（含失败组与续跑组）。
  已达上限且仍有候选组 → `max_groups_exceeded`；用新 `command_id`（或提高
  `max_groups`）可续跑剩余组。
- `max_errors`（默认 1）：累计错误条数（`errors` 中条目；无 `errors` 的
  `error` 组按 1 计）。达到即 `error` 停；累计未达阈值时可继续下一组，但同一组
  本次不会重试。
- `max_duration_sec`（默认 1800；0 不限）：时钟可注入
  `_autorun_chain_clock` 以便确定性测试；只在还有候选组时检查。
- 既有任务配额/租约/重试上限仍由 `_autorun_group_impl` 与服务端逐项执行，
  链不绕过。`approve_pending` 的自动审批仍受既有配置/环境授权约束并写审计。

## 5. 响应结构

```jsonc
{
  "project_id": "...", "command_id": "...",
  "status": "paused",            // 停因，见上表；完成时为 "completed"
  "completed": false,
  "stopped_reason": "paused",    // 与 status 相同
  "stop_detail": "中文说明/下一步建议",
  "policy": {"max_groups": 3, "max_errors": 1, "max_duration_sec": 1800.0,
             "allowed_integration_owners": ["execution", "orchestrator"],
             "terminal_statuses": {"execution": ["MILESTONE_ACTIVE"],
                                   "orchestrator": ["MILESTONE_ACTIVE"]},
             "approve_pending": false, "approval_source": null, "max_workers": 4},
  "budget": {"max_groups": 3, "groups_driven": 1, "max_errors": 1, "errors": 0,
             "max_duration_sec": 1800.0, "elapsed_sec": 1.23},
  "groups": [{"sequence": 1, "group_id": "G1", "mode": "dispatch|resume",
              "outcome": "completed|waiting_manual_approval|waiting_activation|tech_rejected|error",
              "delivery_status": "MILESTONE_ACTIVE", "steps": [...], "errors": [...],
              "stopped_reason": null, "delivered": true, "rejection": {...}}],
  "steps": [{"action": "dispatch|claim|submit|approve|retryround|candidate|deliver|receive",
             "group_id": "G1", "task_id": "..."}],
  "errors": [{"action": "dispatch", "error_code": "ERR_...", "message": "...", "group_id": "G1"}],
  "delivered": false,            // 整链语义：仅当 status=="completed" 时为 true
  "replayed": false,
  "started_at": "2026-...Z", "finished_at": "2026-...Z",
  "snapshot": {...}              // 收尾时的权威执行快照
}
```

`groups[].delivered` 是该单组驱动返回值（旧语义：组产生过 delivery 即为
True，包括 TECH_REJECTED）；顶层 `delivered` 是整链是否全部到达允许终态。
`groups[].rejection` 仅在 `outcome=="tech_rejected"` 且存在
`last_total_rejection` 时出现，含 `failure.code/detail/evidence` 等。

## 6. 幂等与恢复

- 同一 `(project_id, command_id)` 重送：返回值与 `groups`/`steps` 相同，仅
  `replayed=true`；不再调用 dispatch/claim/deliver/receive，不重复授权或交付。
- 重放缓存为进程内 LRU（最多 64 条，`_AUTORUN_CHAIN_REPLAY_LIMIT`）；进程重启
  或换 `command_id` 后：状态本身幂等——达到允许终态的组不会重新派发；已存在
  授权/交付的组不重复授权；`PENDING_GOD`/待激活/被拒收/暂停/撤销状态保持停住，
  不会产生新的命令。
- 响应丢失后的推荐重试：先用原 `command_id` 重送取回缓存；缓存不可用（重启）
  时用新 `command_id` 重试，已完成的组被跳过，只续跑剩余组（`groups_driven`
  只计本次实际驱动的组）。
- `REVOKE_SPEC` 后旧授权不可再 claim/submit；链停 `authorization_revoked`，
  恢复需编排器重新授权/派发（非本入口职责）。

## 7. 测试

`tests/test_autorun_chain.py`（unittest，mock，不触真实 API），使用两组依赖夹具
`TG-R01-UP(SYS-001) → TG-R01-DOWN(SYS-002)` 与三组就绪夹具，覆盖：

1. 两组连续推进：UP 达 `MILESTONE_ACTIVE` 解锁 DOWN，DOWN 也达终态；
2. 单组 `autorun_group` 仍只驱动一组，不顺手推进下游；
3. 第二组人工审批门（`NAR-002` RIGID landing required → `PENDING_GOD`）停
   `waiting_manual_approval`，无 approve/retryround/resolve/activate/deliver，
   下游依赖组未派发；重跑 `groups_driven=0`；
4. 激活门（`total_merge_require_human_approval=True`）：第一次 UP 停
   `waiting_activation`；人工 `activate(UP)` 后第二次驱动 DOWN 并停在 DOWN 的
   `waiting_activation`；未自动 activate DOWN；第三次 `groups_driven=0`；
5. 第一组 `TECH_REJECTED`（篡改交付工件摘要触发 `E8_ARTIFACT_DIGEST`）熔断：
   `SYS-001=REJECTED_BY_GOD`、DOWN 未派发、`groups[0].rejection` 含证据；换
   `command_id` 重跑仍 `tech_rejected` 且不再派发/不自动返工；
6. `PAUSE` / `REVOKE_SPEC` 在第一组 receive 后注入：停 `paused` /
   `authorization_revoked`，只驱动 1 组，下游虽 READY 但未派发；重放缓存生效；
7. 时间预算（`max_duration_sec=1e-9` → `budget_exhausted`，0 组）、
   `max_groups=2` 截停后再用显式 `max_groups=1` 续跑第三组到 `completed`；
8. 累计错误：`max_errors=2` 驱动两个 dispatch 失败组后熔断；默认
   `max_errors=1` 首错即停；
9. 重放/换 `command_id` 重试幂等：dispatch/deliver/receive 计数各 2（两组），
   重放与重试均不新增命令；`authorization_id`/`package_sha256`/`state_revision`
   不变；
10. `orchestrator` owner：UP 交付后停 `waiting_activation`，DOWN 未派发、无
    receive/activate；重跑 `groups_driven=0`；
11. 策略校验：未允许 owner → `unsupported_owner` 且零派发；
    `terminal_statuses` 配 `TECH_ACCEPTED`/`TECH_REJECTED`/`DELIVERED` →
    `ERR_SCHEMA_INVALID`；配置回显与预算配置生效；
12. HTTP 路由：`POST .../autorun_chain` 以 `max_groups=1` 截停，同 `command_id`
    重放，新 `command_id` 续跑到 `completed`。

运行：

```
python -m unittest tests.test_autorun_chain -v
```

## 8. 已知边界 / 后续

- **L2 自动激活**：`TECH_ACCEPTED → MILESTONE_ACTIVE` 的人工 `activate` 仍是
  门；`integration_owner=orchestrator` 时执行层链只到 `DELIVERED` 并以
  `waiting_activation` 停。真正的“跨层闭环”（L2 自动验收/激活并回写后再驱动
  下游）属于 R-02/跨层范围，本改动不伪造。
- **重放缓存不持久化**：跨进程恢复靠状态幂等，不靠缓存；若返回体在进程崩溃时
  丢失，用新 `command_id` 重试。
- **不自动恢复暂停/撤销**：需编排器 `RESUME`/重新授权后，由调用方以新
  `command_id` 继续；暂停期间不允许派单。
- **未接入前端按钮**：属于可选 UI 工作；HTTP API 已可测。
- **不处理 L1/编排层重排/新增组**：仅按当前 `plan.groups` 推进；计划为空时
  `dependency_blocked`。
- **自动审批**：仅在显式 `approve_pending=True` 或既有显式配置/环境变量下
  生效，并沿用既有审计；默认永不自动通过人工门。

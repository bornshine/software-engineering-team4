# L2 / L3 遗留问题与“同一份完成依据”审计

- 审计日期：2026-12-20
- 审计基线：`new-SE`，HEAD `bff3143`（`origin/new-SE` 同步）
- 审计范围：`docs/12_19` 所列 L2-1～L2-6、L3-1～L3-13，以及“L2、L3、最终 QA 是否使用同一份完成依据”
- 审计性质：**只读代码审计 + 定向测试**。未修改业务代码、未提交、未推送；本文档为审计后的整理产物。

---

## 一、结论摘要

当前并没有把先前的问题全部修完：

| 层级 | 已解决 | 部分解决 | 未解决 |
|---|---:|---:|---:|
| L2（6 项） | 3（L2-1、L2-2、L2-3） | 2（L2-4、L2-5） | 0 |
| L2-6 | L2 侧闭环 | 跨层部分未闭环 | — |
| L3（13 项） | 4（L3-1、L3-2、L3-12、L3-13） | 6（L3-3、L3-4、L3-7、L3-8、L3-9、L3-10） | 3（L3-5、L3-6、L3-11） |

“**L2、L3 和最终 QA 对‘什么算完成’没有使用同一份依据**”这一判断**仍然成立，只是范围缩小了**：

- 已经统一的是：发布计划里的**组、任务边、计划版本/哈希**，以及正式发布路径上“谁做最终放行”的运营合同绑定。
- 尚未统一的是：**任务验收标准、检查注册表与版本、场景集合摘要、组级 QA 证据、L2 完成状态、L3 最终报告**。它们仍由不同层各自维护、各自计算，也互不引用同一摘要。

关键结论一句话：**现在统一的是“结构图”，不是“完成判据”。**

---

## 二、L2 逐项审计

### L2-1 `TG-INTEG-RUNTIME` 进入 L2 图和 E1 计划

**状态：已解决（功能闭环）。**

已落地：

- `orchestrator/dag_builder.py:187-215` 生成 `INTEG-RUNTIME`，并加入 `integ_ids`，`QA-FINAL.depends_on` 包含它。
- `orchestrator/e1_planner.py:231-246` 生成 `TG-INTEG-RUNTIME` 组，并做 DAG 无环检查、组依赖传播；`:338-359` 标记为 integration 组。
- `orchestrator/engine.py:4318-4322`：`QA-FINAL` 前置未满足时返回 `ERR_QA_FINAL_NOT_READY`。

验证：`tests/test_v67_l2_l3_joint_virtual.py` 2 项、`tests/test_viz_topology.py` + `tests/test_v6_architecture.py` 35 项（跳过 2）通过。

残余风险：

- 生产 DAG 使用 `se_contracts/release_plan.py::runtime_task`，而联合测试的逐字段 parity 断言比对了另一个 helper；因此“逐字段 parity 已由测试保护”并不成立。L3 的 `enrich_context` 会补齐指导信息，当前未见功能破坏。
- 虚拟测试使用 mock 模型/Worker，不是实际模型 E2E。

---

### L2-2 场景作者化移出项目锁

**状态：已解决。**

已落地：

- `orchestrator/engine.py:534-539` 增加项目级 authoring 锁表；`:2271-2310` 将 G2 rewrite 拆为“锁内取快照 → 持 author 锁做耗时作者化（不持项目锁）→ 重新加载后应用”。
- `orchestrator/engine.py:2502-2567`：dispatch 缺场景时在 author 锁内完成并重新检查 fresh，不持项目锁。
- `orchestrator/job_runner.py:25-26,80-130`：排他动作与冲突拒绝。

验证：`tests/test_l22_async_dispatch.py` 4 项通过（HTTP dispatch 返回 `202/PENDING`、direct dispatch 同步幂等、并发只作者化一次、G2 不持项目锁）。

残余风险：

- `_scenario_author_locks` 是单进程 `threading.Lock`，多进程/多实例编排器不互斥。
- G2 第三段重新加载会话后没有复核第一段读取的 `spec_version`/fingerprint 未变；若期间版本被提升，可能短暂写入旧指纹 bundle（后续 inspect 会标 stale，但本次提交不会直接拒绝）。
- 真实 LLM 下的锁竞争未验证。

---

### L2-3 场景版本与失效机制

**状态：已解决。**

已落地：

- `se_contracts/scenario_policy.py:36-37` 定义 schema/policy 版本；`:324-338` 计算 fingerprint（含 policy、req/spec、requirements、contract）；`:365-405` 判定 `outdated_schema_version`、`req_id_mismatch`、`policy_version_mismatch`、`fingerprint_mismatch`、`coverage_gap`。
- `se_contracts/scenario_runner.py:743-965` 作者化后执行 validate + coverage 断言并写 meta。
- `orchestrator/engine.py:2529-2536`、`execution_plane/total_verify.py` 只复用 `fresh and scenarios` 的场景。

验证：`tests/test_l23_scenario_policy.py` 7 项通过，包括 stale 原因、L2 stale 重写/fresh 复用、JS 回放往返。

残余风险：

- 新鲜度是元数据/ID 级校验；覆盖与同义反复检查是启发式，语义正确性仍靠回放/QA。
- 作者化失败会记录 `error_out` 后回退确定性场景；真实 LLM 路径未验证。

---

### L2-4 组级 L2 QA 放行旧骨架

**状态：部分解决。**

已落地：

- `se_contracts/level2_qa.py:1963-2092` 增加确定性预检：候选清单、必备产物存在/非空、声明测试、runtime 入口、关键代码摘录截断。
- `se_contracts/level2_qa.py:1320-1391` 的提示词提供完整 manifest 与 grounding，并要求 `contract_checks`。
- `se_contracts/level2_qa.py:2280-2370` 的 `_apply_l2_contract_gate` 对缺失/非布尔/False/确定性违规 fail-closed。
- `orchestrator/e8_receiver.py:463-492,573-583` 传入 `candidate_files`；`execution_plane/total_verify.py:751-774` 传入完整产物清单。

验证：`tests/test_l2_qa_contract_gate.py` 11 项通过（完整包通过、旧骨架拒、缺声明测试拒、入口未接线拒、截断拒、checks 缺失/False 拒等）。

**关键缺口：**

- 组级 QA 审的是每个任务的 `output_contract`、任务验收标准和 worker 自报产物清单。
- 最终 QA（`orchestrator/engine.py:4337-4392`、`execution_plane/total_merger.py:2010-2029`）审的是 `QA-FINAL` 任务，只有单条总验收标准，`required_files=[]`，声明测试为空。
- `se_contracts/context.py:950-962`、`:674`、`:1049-1053` 表明 QA-FINAL 没有逐任务的契约门上下文；`level2_qa.py:1992-2016` 因此 `gate_active=True` 但实际确定性门基本空转，主要剩模型自报 `contract_checks` 和截断检测。
- 组级逐任务 QA 证据不会在最终 QA 复用或引用。

结论：组级闭环有所补强，但**最终 QA 的验收依据明显更弱，且与组级不同源**。

---

### L2-5 契约提示词与审校白名单冲突

**状态：部分解决。**

已落地：

- `se_contracts/context.py:33` 共享 `CONTRACT_ID_PATTERN`；`:69-91` 白名单只来自真实 state/event/input；`:111-191` 区分契约 ID 与内部键，`submittedEvidence/currentDay/phase` 不再按契约 ID 拒绝；`:239-287` 清理领域提示；`:576-630,1049-1053` 示例 ID 与 `allowed_contract_ids` 同源。
- `execution_plane/service.py` 中生产提示的 `ST_CURSE_LOCKED` 已改为自然语言，幽灵 ID 已从当前生产提示清除。

验证：`tests/test_contract_symbol_single_source.py` 13 项通过；`tests/test_l3_small_fixes.py` 相关项通过。

残余缺口（已复现）：

- `se_contracts/level1.py:30` 仍使用独立正则 `CONTRACT_IDENT_RE = re.compile(r"\b(?:ST|EVT|IN)_[A-Z0-9_]+\b")`，`:216-220` 自己构造白名单，`:286` 用它扫描。
- 对中文紧邻的幽灵 ID（如 `// 使用ST_CURSE_LOCKED标记破咒`），旧正则抓不到，而共享 `find_unknown_contract_ids` 能抓到。
- 没有测试直接驱动 L1 该规则的 CJK 紧邻场景。

结论：提示词和共享白名单已基本修好，但 **L1 守卫还没接入同一套符号判定**，存在绕过面。

---

### L2-6 返工收敛与终检失败状态

**状态：L2 侧已解决；跨层未闭环。**

已落地：

- `orchestrator/engine.py:285-315` 默认 `max_rounds=3`、`no_progress_rounds=2`。
- `orchestrator/engine.py:3463-3669` 实现轮次上限、连续无进展（失败签名 + 失败任务文件内容均不变）、单任务 attempts 三类停止条件。
- `orchestrator/engine.py:3671-3750` 持久化升级、`block_project → BLOCKED`、发送 `execution_control(PAUSE)`。
- `orchestrator/engine.py:3990-4152` E8 接收收敛计划并回传 `rework_stop`；`:3275-3366,4531,4685-4694` QA-FINAL 失败流转与 L3 快照失败同步。

验证：`tests/test_l26_rework_convergence.py` 12 项通过（上限、无进展、单任务 attempts、BLOCKED 与人工 resume、QA_FAILED、L3 失败幂等同步等）。

残余缺口：

- `rework_stop` / `rework_task_ids` 在 `execution_plane` 没有消费点，实际停止依赖 L2 的 PAUSE 控制，且只在 `block_project` 时发送。
- L3 自己的 `rework_generation` 预算与 autorun 停止语义仍未接入 L2 的停止计划。
- 测试是 mock 引擎状态机，不是真实跨层自动停止 E2E。

---

## 三、L3 逐项审计

### 已解决（4 项）

#### L3-1 合流假绿、强制清单、候选哈希、真实入口

**状态：已解决。**

- `se_contracts/release_evidence.py:101-171` 基于实际 git/outcome 生成候选回执并核对强制组输出。
- `execution_plane/total_merger.py:1166-1222` 持久化候选/发布回执；`:1197-1222` 拒绝空 `candidate_commit` 的候选。
- 发布门核对必需文件、候选 SHA/树与当前 HEAD、真实 QA 入口证据；仅有 PASS 清单、缺文件、缺入口均失败。
- 回归：`tests/test_l3_release_hard_gate.py:161,183,238,268,289,306,330` 等覆盖缺输出、缺真实入口、真实浏览器点击、候选污染、计划缺组。
- 覆盖限制：既不是完整生产真实 E2E，部分测试仍用 fixture 手工构造并 patch L1/L2；Godot 等其它引擎未全部适配。

#### L3-2 `candidate_commit=null` 制品追溯断链

**状态：已解决。**

- 正式 `record_merge`/发布路径（`execution_plane/total_merger.py:1197-1222`）在候选回执缺失或 `candidate_commit` 为空时拒绝产生可发布记录。
- 候选回执 identity 包含 `candidate_commit/candidate_tree/package` 等字段。
- 残留：没有单独针对“历史 null 输入”的回归测试；旧历史记录不会自动回填，只会在重新验收时被门拒绝。

#### L3-12 生产者提示词幽灵 `ST_CURSE_LOCKED`

**状态：已解决。**

- `execution_plane/service.py` 的生产提示已改为自然语言“破咒后的锁定状态”，不再硬编码该标识符。
- 共享层 `se_contracts/context.py` 的白名单与示例同源；`tests/test_contract_symbol_single_source.py`、`tests/test_l3_small_fixes.py` 有覆盖。
- 文档 `docs/v6.6_l2_remediation_and_joint_verification.md` §六 的“L3-12 未修/未改 L3 提示词”已过时；当前实际代码已修。其余生产提示尚未全部动态模板化只是改进建议，不影响该幽灵 ID 的判定。

#### L3-13 模型升级日志与实际切换不一致

**状态：已解决。**

- `execution_plane/escalation.py:121-199` 达阈值返回 effective agent；不切换时记录 reason。
- `execution_plane/ai.py:2263-2286` runner 使用 effective agent；`execution_plane/service.py:4330-4338,3970` 持久化并发送升级事件。
- 回归：`tests/test_program_escalation.py:233,249,255,265` 覆盖实际切换、未达阈值、冲突保持、服务事件。

---

### 部分解决（6 项）

#### L3-3 `set_expected_groups` 接受不完整清单

**状态：部分解决。**

- 已修：`execution_plane/service.py:2724-2732` 在存在 `published_plan` 且传入组非空时，要求传入集合等于计划组；缺组抛 `ERR_EXEC_CONFLICT: 交付组清单必须与执行计划一致`。`1315be5` 把完成 blocker 改为按合同 approved required 组判定。
- 回归：`tests/test_l3_release_hard_gate.py:330` 验证缺计划最后一组被拒绝。
- 残留：`execution_plane/total_merger.py:1513-1532` 的 `TotalMerger.set_expected_groups` 本身仍只是覆盖，不校验完整计划；服务层只拦非空值，传 `null` 可清空。无 `published_plan` 的旧/直通/mock 路径仍可少组完成。

#### L3-4 `run_qa_final` 失败仍 HTTP 200、原因/状态矛盾

**状态：部分解决。**

- 已修：`blocking_reasons` 与 `release_blockers` 已统一到合同 required 组、QA/场景实际证据；避免“清单 PASS 但总门拒绝”。
- 残留：`execution_plane/server.py:2714-2719` 正常返回一律发送 HTTP 200；`execution_plane/service.py:3057-3101` 的 `run_qa_final` 把失败放在 `status=FAILED` 业务字段。业务失败后状态可回退（`QA_FINAL_RUNNING → COLLECTING`）与 HTTP 成功语义不一致；没有完整状态流转/回退回归。

#### L3-7 合流侧 `_ensure_scenarios` 随机重著/命名漂移

**状态：部分解决。**

- 已改善：`execution_plane/total_verify.py:622-703` 现在优先复用 fresh bundle，只对缺失或 stale 的 SYS 调作者流程；`se_contracts/scenario_policy.py:37,365-405` 定义 stale 原因。
- 回归：`tests/test_l23_scenario_policy.py:193` 验证 stale 刷新/fresh 复用。
- 残留：stale 触发后仍自动生成，没有固定种子、审批或旧/新场景 diff 审阅；策略版本/模式升级仍可能导致场景文本漂移。L2 批准的场景与 L3 合流时实际执行的场景没有同一摘要绑定。

#### L3-8 历史 spool 验签噪声与密钥生命周期

**状态：部分解决。**

- 已修：`run_all.py:24-131` 将通道密钥原子持久化，同 channel 重启复用；显式环境变量优先。`tests/test_l3_small_fixes.py:38,57,78` 覆盖。
- 残留：`execution_plane/remote.py:225-228` 的 `incoming()` 仍扫描全部历史 spool；`execution_plane/service.py:1258-1303` 对验签失败仅追加 `errors`，无死信隔离、`degraded` 标注或同步接口非 2xx；无历史无效签名噪声的回归。

#### L3-9 Windows 大小写路径冲突

**状态：部分解决。**

- 已修：`engine_plugins/contracts.py:23-31` 统一小写规则；`:34-90` 提供 `normalize_system_skeleton_paths`；`engine_plugins/builtin/web_canvas_ts/plugin.py:143-147` 的 `inject_harness` 实际调用；`orchestrator/tech_bootstrap.py` 写域使用小写。
- 残留：`plugins/engines/html5-web/plugin.py:1193` 的 `inject_harness` 未调用小写归一化；`se_contracts/release_evidence.py:20-41` 的树冲突检查基于 casefold（拒绝而非物理修正）；测试只覆盖规则/函数/writable paths，没有真实 Windows Git 全流程覆盖。

#### L3-10 429/超时/预算/实际模型

**状态：部分解决。**

- 已修：`execution_plane/ai.py:85-90` 超时与尝试上限；`:93-152` 指数退避与 Retry-After（含 HTTP-date）；`:1384-1415` 可重试状态码；`:1397-1406` 失败详情带 `upstream_status/attempts/timeout/model`；`:1447-1470` 响应格式错误详情。`tests/test_v64_l3_retry.py`、`tests/test_l2_l3_model_resilience.py` 有覆盖。
- 残留：
  - `execution_plane/ai.py:1135` 每次 HTTP 尝试前递增 `self.count`，429/超时/失败重试仍扣调用预算；没有“仅成功计费/重试配额”的公平语义。
  - 记录的成功模型主要是请求/回退别名（`service.py:5280,5397`，repair `:5605-5606`，worker `:5669-5670`），不是上游响应返回的实际服务模型。
  - `execution_plane/service.py:808-833` 运行中仍可改 roster/revision，缺少进行中锁定或基线 pin。
  - 部分 `materialize` 文件清单错误仍被泛化（`ai.py:1832-1835`）。

---

### 未解决（3 项）

#### L3-5 `reject_total` 后 manifest/package/委托回执陈旧

**状态：未解决。**

- `execution_plane/total_merger.py:2408-2433` 的 `reject_total` 只清 completion、递增 `rework_generation`、置 `REWORK` 并发事件；不重建/刷新发布清单、package 哈希或候选/委托回执。
- `execution_plane/service.py:3194-3272` 的 `_emit_v6_delivered` 要求有效回执；旧包重投仍按 `package_sha256` 去重，reject 没有让旧 package 身份失效。
- 没有 `reject → rework → 再次 deliver → L2 receive` 的全链回归。

#### L3-6 `restore_version` 对 SYS 任务缺少独立验收场景

**状态：未解决。**

- `execution_plane/service.py:4708,4783-4825` 的恢复路径仍只重著 L1/harness，然后走 L1 恢复；没有按 SYS 任务重著验收场景。
- `tests/test_restore_version.py` 仅覆盖 BOOT/版本恢复，无 SYS restore → 场景重著覆盖。

#### L3-11 `autorun` 长耗时同步 + 业务失败/no-op 全 HTTP 200

**状态：未解决。**

- `execution_plane/server.py:984-1002` 的 `autorun_group` 仍持锁同步执行整组；`:2642-2653` 路由执行完统一 `_send_json(200, res)`；`:2656-2669` 的 `autorun_chain` 同样 200。没有 `202 + job_id` 异步任务或轮询/SSE。
- 无步骤/no-op、带 `ERR_EXEC_AI_PROVIDER` 等失败仍返回 200，无明确业务错误码；`e99e4c3` 只是 SQLite 超时/锁序调整，不解决本项。

---

## 四、“同一份完成依据”专项分析

### 4.1 已经统一的部分

1. L2 发布计划冻结了 `groups`、`task_edges`、`plan_version` 与 `plan_sha256`。
2. L3 通过 `adopt_published_plan_graph` 把 `XINTEG-*` 和跨模块硬边同步进自己的任务图。
3. 服务层在存在 `published_plan` 时，要求 `set_expected_groups` 的传入值与计划组一致。
4. `ReleaseContract` 校验发布计划的组集合、引擎、`plan_sha256`，正式发布路径最终收敛到 L3 总合流器 + 运营合同。
5. 组级/发布门已有候选哈希、场景绑定、发布历史回执、真实入口等硬门。

### 4.2 尚未统一的部分

1. **L2 完成态与 L3 完成判定断链。**
   - `orchestrator/engine.py:3312-3322` 的 `_sync_l3_integration_qa_state` 只在 L3 `passed is False` 时把 L2 置 `QA_FAILED`；`passed=True` 只保存快照并返回 `changed=False`。
   - L2 的 `AWAITING_RELEASE` 只在 legacy `engine.run_qa_final` 设置，而默认 `integration_owner=execution` 下该函数被 `_require_legacy_integration_owner` 拒绝。
   - 结果：可能出现 L3 已 `RELEASED`、L2 仍 `RUNNING`，G4 也无法收尾。没有单一 API 能回答“到底完没完”。

2. **验收内容没有进入统一摘要。**
   - `se_contracts/release_plan.py:23-33` 的发布计划只有组、边和 `acceptance={engine, handoff_sha256, scenarios:"approved-by-plan"}`。
   - 不含任务验收标准、检查注册表或阈值、场景清单摘要、报告/candidate 哈希。
   - `check_config_sha256` 只进入 L2 handoff 描述与 L3 展示接口；`total_merger` 不消费，最终证据里的 `check_version` 仍是默认常量 `orch-check/1.0.0`。注册表/阈值变更不会自动令旧取证失效。

3. **`expected_groups` 仍存在绕过路径。**
   - 服务层仅在传入值非空且存在 `published_plan` 时校验；传 `null` 可以把期望组清空。
   - `total_merger.py:1534-1555` 的 `_completion_blockers` 在无合同时退回 `expected_groups`/空列表。
   - 无合同/mock 分支下，只要存在任一合流包使 `merged_count>0` 就可能满足；`_run_qa_final_locked` 会把未合流 SYS 任务从 `sess.tasks` 删除并记 `scoped_out_sys_tasks`，若报告消费者不读该字段会误以为全量完成。

4. **最终 QA 的验收语境不与 L2 当前计划/会话绑定。**
   - `run_qa_final` 的 `_qa_context` 顺序：调用方传入的 session/bundle → 最后一个带 session 的包 payload → `ensure_session` 合成最小上下文。
   - 不校验传入 session 是否等于 L2 当前会话或发布计划对应 handoff；`synthetic_context` 只记录、不阻断。最终 QA 的 `QA-FINAL` 验收依据可能来自旧包或合成环境。

5. **场景批准物有三个不同载体。**
   - L2 发布计划：字面量 `"approved-by-plan"`；
   - L3 组级：`_ensure_scenarios` 现场生成/锁定任务级场景；
   - 最终 QA：运营配置 `contract.scenario_files` 摘要 + `html_cases`。
   - 三者之间没有同一场景集合/版本/哈希贯穿；L2 无法证明它批准的场景就是 L3 实际执行的场景。

6. **组级 L2 QA 与最终 QA 不是同一套口径。**
   - 组级按每个任务的完整输出契约与任务 AC 审；最终 QA 以 `QA-FINAL` 任务重算，确定性门基本空转（见 L2-4）。
   - 最终 QA 不读组级/逐任务 L2 QA 报告，也不在 `QaFinalReport` 引用其证据摘要。
   - 组级通过并不会成为最终完成的免检依据；最终重算失败仍会推翻组级结论。

7. **`QaFinalReport` 与 L2 基线不可直接比较。**
   - 最终报告绑定 L3 git 的 `head_commit/head_tree`、`rework_generation`、`release_evidence`、`release_receipt` 等。
   - L2 baseline 使用 `project_baseline/v2`、L2 主工作区 head/tree、`integration_baseline_sha256`、`session.canonical_sha256`。
   - 两者不含共同摘要，无法直接断言“这份 L3 报告就是针对这份 L2 验收基线生成的”。

8. **默认 execution owner 的 E2E 测试缺失。**
   - `tests/test_v67_l2_l3_joint_virtual.py` 使用 `integration_owner="orchestrator"` + `force_mock=True`，覆盖 legacy owner。
   - 没有测试覆盖：L2 派发 → L3 验证/declare_complete/QA-FINAL/accept_total → L2 完成状态投影/UI。
   - 也没有负例测试：`expected_groups` 为空/子集、无合同完成、`scoped_out_sys_tasks`、`synthetic_context`、注册表变更、场景摘要漂移、L2 session 漂移。

### 4.3 判断

- **正式发布路径**（有运营合同、有 `published_plan`、非 mock）的“最终放行”已较强地收敛到 L3，且组/图/计划哈希一致。
- 但“什么算完成”仍同时存在：L2 自己的 legacy QA-FINAL/G4、L3 的 `expected_groups`/complete/QA-FINAL、运营 `ReleaseContract`、最终报告四套判定；检查注册表/场景/任务 AC 未进入同一摘要。
- 因此，**问题只能算部分缓解，不能算解决**。

---

## 五、整改划分：联合解决 vs L3 独立解决

### 5.1 必须由 L2 与 L3 联合解决

| 优先级 | 事项 | 涉及问题 | 联合内容 |
|---|---|---|---|
| P0 | 统一完成权威与 L2 完成态回写 | L2-4、L2-6、L3 最终 QA | 明确 execution owner 下以 L3 报告为准；L2 保存只读完成投影/报告引用；正式路径不再等待 legacy `AWAITING_RELEASE`；G4/UI/API 统一读取同一状态 |
| P0 | 统一验收摘要 `acceptance_basis` | 全部“完成依据”问题、L2-4 | 把检查注册表/版本、阈值、任务验收标准摘要、场景清单/哈希、组规则纳入发布计划或紧邻的验收摘要；L3 发布门、最终报告校验并记录同一 `acceptance_basis_sha256` |
| P0 | `expected_groups` 与发布计划强一致 | L3-3 | 服务层与 `TotalMerger` 都拒绝 `null`/空/子集；完成 blocker 一律以发布计划 required 组 + 合同 optional 规则为准；无 `published_plan` 时不得进入子集完成路径 |
| P0 | 场景单一来源 | L3-7、L3-6、L2-3 | L2 批准的场景集合/版本/摘要写入发布计划；L3 组级与最终 QA 只消费同一批准物；`_ensure_scenarios` 与 restore 不再静默自动生成未审批场景；不通过则阻断 |
| P0 | `reject → rework → deliver → receive` 回执契约 | L3-5 | L3 在 reject 后刷新 manifest/package/候选/委托回执并幂等重发；L2 接收侧按新回执验收、清旧包去重；补真实跨层全链测试 |
| P1 | QA-FINAL 失败/阻塞状态同步 | L3-4、L2-6 | 统一 L3 失败/回退状态与 L2 `QA_FAILED`/`BLOCKED`、升级事件的对应关系；明确哪些回退可重试、哪些需人工恢复，并加不变量测试 |
| P1 | 最终 QA 上下文与组级证据绑定 | 完成依据缺口、L2-4 | 最终 QA 必须绑定当前权威 session/handoff/plan；live 禁止或阻断 `synthetic_context`；`QaFinalReport` 引用组级 QA 证据摘要及最终重算关系 |
| P1 | 默认 execution owner E2E + 负例 | 完成依据回归缺口 | 覆盖正式链路与 `expected_groups`、无合同、子集裁剪、注册表变更、场景漂移、会话漂移等负例 |

### 5.2 L3 可独立解决（不需改 L2 契约）

- **L3-8**：历史 spool 无效签名隔离/死信、`degraded` 标记、同步接口错误语义；密钥持久化部分已完成。
- **L3-9**：`html5-web` 等引擎统一调用小写路径归一化；发布校验做大小写兼容或纳入统一规范化。
- **L3-10**：429/超时重试预算公平性、上游真实模型记录、运行中 roster 锁定、更细的格式错误诊断。
- **L3-11**：`autorun` 改异步 `202 + job_id`、轮询/SSE、失败/no-op 返回明确业务错误码。
- 另：**L3-1、L3-2、L3-12、L3-13 已完成**；其中 L3-2 可补“null 历史输入”回归测试。

### 5.3 建议执行顺序

1. **先定“一件事是否完成”的唯一权威**：完成态回写 + `acceptance_basis` 契约。
2. **再封堵完成判定的绕过面**：`expected_groups`、最终 QA 上下文、场景批准物。
3. **再打通返工/失败回路**：L3-5 回执刷新、L3-4/ L2-6 状态同步。
4. **最后做 L3 独立体验/运维项**：L3-8、L3-9、L3-10、L3-11。
5. 每步都补默认 `execution` owner 的跨层测试，最后跑全量回归并只推 `new-SE`。

---

## 六、本轮定向验证记录

以下为审计期间实际运行的定向测试，均通过：

- `tests.test_l3_release_hard_gate` + `tests.test_l3_small_fixes`：25 tests OK
- `tests.test_contract_symbol_single_source` + `tests.test_l23_scenario_policy` + `tests.test_program_escalation`：34 tests OK
- L2 侧：
  - `tests.test_l22_async_dispatch`：4 OK
  - `tests.test_l23_scenario_policy`：7 OK
  - `tests.test_l2_qa_contract_gate`：11 OK
  - `tests.test_contract_symbol_single_source`：13 OK
  - `tests.test_l26_rework_convergence`：12 OK
  - `tests.test_v67_l2_l3_joint_virtual`：2 OK
  - `tests.test_viz_topology` + `tests.test_v6_architecture`：35 OK（跳过 2）

限制：

- 未重跑全量回归；未运行真实模型/真实生产 E2E；未验证其它引擎完整链路。
- 本轮只读审计未修改任何受跟踪代码；已有 `v6.6` 文档中“L3-12 未修”的描述已过时，以本文档第三节为准。

---

## 七、工作区与交付说明

- 本文档：`docs/12_20_l2_l3_remaining_audit.md`
- 审计基线：`new-SE` `bff3143`（与 `origin/new-SE` 一致）
- 本轮**未修改业务代码、未提交、未推送**；后续若开始整改，建议另起提交并在完成后仅推送 `new-SE`，不合并 `main` 或其它分支。

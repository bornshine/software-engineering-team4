# L2 编排层改造完整设计方案（v2.4）：两级验收契约、真实接缝检查、置信度归因与 L1 双向能力回流

> **文档版本**：v2.4（四轮源码交叉评审最终封版 · **先冻接口 A0a-0，直接按表编码**）  
> **日期**：2026-12-21  
> **适用基线**：`new-SE`（承接 `docs/12_20_l1_l2_l3_acceptance_contract.md` 与 168 轮 Godot 全链路实证）  
> **实施策略**：拆分为 **A0a（先冻回执契约 A0a-0 → 纯静态接缝闸门 + 独立台账 + `reject_total` 恢复闭环）** → **A0b（单条真实交互接缝 + L2 独立复跑 + 人工 `change_request/v2`）** → **A1~A2（Stage A 扩面，全人工分诊、零自动降标）** → **Stage B（真跑样本 + Shadow Mode 达标后再开自动包络）**。  
> **关联文档**：
> - `AGENTS.md`（§2.1 编排器架构、§3 当前状态与下一阶段任务）
> - `docs/12_20_l1_l2_l3_acceptance_contract.md`（L1→L2→L3 验收契约分层总体约定）
> - `docs/layer1_to_orchestrator_contract.md`（L1→L2 冻结交接契约 v1.2 与 Delta RFC）
> - `docs/orchestrator_layer_spec.md`（L2 编排层工程规范）
> - `docs/12_20_repair_list_for_codex.md`（168 轮真跑沉淀的问题与实证）

---

## 修订记录

### v2.3 → v2.4（四轮评审最终 6 项收口修正，全部闭环）

| 序号 | v2.3 残留问题（源码实证） | v2.4 最终修正 | 章节 |
| :---: | :--- | :--- | :--- |
| **R5-1 (P0)** | 接缝 `FAILED` 后缺少“谁发现 → 谁判责 → 调什么动作重开 → 如何传给 L3”的恢复闭环 | 直接接通现有 **`reject_total(rejected_group_ids/rejected_task_ids)`**（`service.py:3433-3442, 3559-3577`；`total_merger.py:3142` 已允许在 `COLLECTING`/`REWORK` 下执行）；补齐 `max_seam_rework_attempts` 连续失败上限与升级路径；A0a-3 强制补“失败→阻断→重开→改版合入→新回执 PASS→放行”完整恢复测试 | §4.1、§4.4、§9 |
| **R5-2 (P0)** | Git 快进（`total_merger.py:1624`）与 SQLite 写 `MERGED`（`:1751`）不能放进同一事务；旧 head 失效范围写窄；回执主键缺 `runner/harness/build` 摘要 | 1）严格改为 **“快进前写 `promotion_pending` 意图 → Git 快进 → 单一 SQLite 事务写 `MERGED` + 失效旧行 + 建 `PENDING` → 崩溃走现有 `reconcile()`（`:3198-3202`）重放恢复”**；<br>2）任何新 head 产生时将**旧 head 全部未归档行置 `SUPERSEDED`**，且所有查询强制带当前 `head_tree_sha256`；<br>3）回执主键扩展加入 **`runner_env_digest`**（含 runner/build_smoke 配置/harness/工具链摘要） | §4.1、§4.4、§9 |
| **R5-3 (P1)** | R4-1 只定义了 `failure_category` 缺失降级，未定义 `failing_symbol_or_path` 或 `defect_type` 缺失/自由文本时的行为 | 明确 **`(check_id, failure_category, failing_symbol_or_path)` 三元任一缺失或非法，一律不计入自动 CCR 计数**（仅作审计，`defect_type` 先按固定枚举归一化）；Stage B 必测分别缺失 3 个字段的负例 | §5.1、§9 |
| **R5-4 (P1)** | `SEAM.BUILD_AND_ENTRY_STATIC` 未限定 `trigger_groups`，过早触发会因入口组未合入导致假失败 | 规定 `SEAM.BUILD_AND_ENTRY_STATIC` 的 `trigger_groups` **必须包含入口生产组（`TG-BOOTSTRAP-TECH` + `TG-INTEG-RUNTIME`，或绑定全部必需组已合流检查点）**，写入 `AcceptanceCompiler` 校验规则与 A0a 单测 | §4.2、§9 |
| **R5-5 (P1)** | L2 独立复跑未说明如何获取最终树（同机/跨机）、如何用自有 runner 与对抗测试 | 明确同机只读 `git worktree`/`git archive` + 跨机经 `ArtifactBlobStore`/鉴权端点拉取 `tree_archive_ref`（核验 `tree_archive_sha256` 与 `head_tree_sha256`），**必须运行 L2 本机 `seam_runner.py` + L2 本地 G2 场景**；A0b-1 强制补 **“L3 PASS、L2 复跑 FAIL → `ERR_L2_SEAM_RERUN_DISAGREEMENT` 拒投 `RELEASED`”** 对抗单测 | §4.1、§9 |
| **R5-6 (P2)** | A0a 跨 6 个模块，需先冻结回执接口再并行实现；缺连续接缝失败重试上限 | 新增 **§4.4 冻结接口契约**（`SeamVerifyReceipt` JSON Schema、`check_records` 最小字段、`SeamReceiptStatus` 状态机、6 个错误码）与 **A0a-0 优先冻结任务**；A0a 起设 `max_seam_rework_attempts = 2`（超限转人工升级/导出 `change_request/v2`） | §4.4、§8.1、§9 |

### v2.2 → v2.3（封版前最终 6 项硬缺口与工程加固）

| 序号 | v2.2 残留缺口（源码实证） | v2.3 封版修正 | 章节 |
| :---: | :--- | :--- | :--- |
| **R4-1 (Stage B P0)** | `VerifyFinding`（`se_contracts/schemas.py:542`）仅有 `ac_id/result/defect_type/evidence/...`，没有 `failure_category` 与 `failing_symbol_or_path`，R3-8 错误指纹无数据来源 | 明确 Stage B 前置扩展 `VerifyFinding` 结构化枚举 `failure_category` + `failing_symbol_or_path` 并同步 L2 QA 归一化器；**旧回执缺字段时降级为 `sha256(check_id, defect_type)` 仅记日志、明确不触发自动 CCR**；补“同条款不同类别不触发 CCR”单测 | §5.1、§8.1 |
| **R4-2 (A0a P0)** | `integration.py:190` 两个枚举均无 `SEAM_FAILED`，塞进 `TotalPackageStatus` 会污染合流与 `DIRTY` 传播；回执持久化、崩溃恢复、L2 传递与幂等未定义 | **不改包/集成状态枚举**，在 `TotalStore`（`execution.sqlite3`）新增独立台账表 **`total_seam_receipts`**（幂等主键、单事务失效/建 `PENDING`、重启 `run_pending_seams()` 恢复、原始证据落盘、沿现有 HMAC `exec-protocol/v2` 回传摘要） | §4.1、§8.1 |
| **R4-3 (A0a P0)** | `SEAM.BUILD_AND_ENTRY_SMOKE` 易混淆静态预检（`check_*_entry_contract`）与发布终局门（`run_*_entry`，需打通 `playing→won`），导致早期接缝大量假失败 | 明确改名为 **`SEAM.BUILD_AND_ENTRY_STATIC`**：阶段性接缝仅复用/补跑构建冒烟 + 静态 `check_html_entry_contract` / `check_godot_entry_contract`；完整 `run_html_entry` / `run_godot_entry` 严格保留在 `QA-FINAL`；补“契约齐全但未通关：静态接缝 PASS、终局门 REJECT”对照单测 | §4.2、§9 |
| **R4-4 (P1)** | 三层防自证第三层“L2 可独立重跑”是可选表述，等于保留 L3 自证口子 | 改为**强制规则**：所有 `HARD` 类 `replay_scenario` 接缝，在 `AWAITING_RELEASE → RELEASED` 投影前，**L2 必须**在自有只读工作树中对最终 `head_tree_sha256` 独立重跑一次 | §4.1、§9 |
| **R4-5 (P1)** | A0 横跨 6 个模块仍偏大，容易出现半成品状态 | 拆分为 **`A0a`**（纯静态接缝闸门 + `total_seam_receipts` 台账 + L3/L2 双阻断，固定 handoff 夹具独立可交付）与 **`A0b`**（`seam_scenario/v1` + 1 条真实 HTML 交互接缝 + 人工 `change_request/v2`） | §8.1、§9 |
| **R4-6 (P2)** | Shadow Mode 样本量与分母口径不足；`build_smoke` 缓存键仅按树哈希；`active_threshold` 若写进 G2 场景字节会与自动调标冲突；新标签缺文档双源同步项 | 1）Shadow Mode 提高至 **`N >= 50`**（`N >= 20` 仅标试运行经验门槛）并明确两项分母；2）`build_smoke` 缓存键改为 `(head_tree_sha256, build_smoke_config_sha256, harness_template_version, engine_toolchain_version)`；3）写死 G2 冻结场景只引 `threshold_ref`，数值 `active_threshold` 仅在 `acceptance_contract/v1` 运行时求值；4）A0a 强制同步更新 `12_20_l1_l2_l3_acceptance_contract.md`、`layer1_to_orchestrator_contract.md` 与 `AGENTS.md` | §3.2、§4.2、§6.2、§8.1、§9 |

### v2.1 → v2.2（对照源码自查发现的 9 项实现级问题）

| 序号 | v2.1 问题（源码实证） | v2.2 修正 | 章节 |
| :---: | :--- | :--- | :--- |
| **R3-1 (P0)** | v2.1 规定的标签 `[TARGET target<=V range=MIN~MAX]` 与现有解析器不兼容：`deliberation/step3_tree_fill.py:91-125` 的 `_AC_STRENGTH_TAG_RE` 要求 `TARGET` 后紧跟 `range=`，匹配失败会走 `else: tag = "[HARD]"`，把新格式条目**静默升级为 HARD** 并把原标签残留在正文；`tests/test_l1_acceptance_intent.py:20` 的 `TAG_RE` 同样会判不合法 | 改为 **`[TARGET range=MIN~MAX target<=V]`（`target` 放在 `range` 之后）**：旧正则 `range\s*=\s*([^\]]+)` 会把 `0.5s~1.0s target<=0.5s` 整体当作 range 原样保留，旧解析器、旧测试与旧 L2 读者均不降级为 HARD；新解析器再从 range 尾部拆出 `target` | §3.1 |
| **R3-2 (P0)** | `TARGET` 自动调标的前提是“有实测数值”，但当前检查体系只产出 `PASS/FAIL`（`CheckEvidenceRecord.result`），没有任何数值探针；像“肉眼可区分 0.5s”这类条款根本无法机测 | `target_spec` 新增 **`measurement` 绑定**（数值探针 `probe_check_id` + 结果字段）；**没有已注册数值探针的 TARGET 一律 `auto_adjustable=false`**，按 `qa_rubric` 人工/QA 判定 | §3.2 |
| **R3-3 (P0)** | 接缝结果只在 L2 侧阻塞 `QA-FINAL`，但默认 `integration_owner="execution"` 下 QA-FINAL 与发布在 L3 `TotalMerger` 执行（`total_merger.py:1975 _completion_blockers`、`:2038 declare_complete`、`:2437 run_qa_final`），而 L3 图里根本没有 XINTEG（`release_plan.py:38` 过滤）。L3 可能在 L2 核销前就完成 QA-FINAL 与打 tag | 把 `seam_checkpoints` 写进已发布计划，并在 **L3 `_completion_blockers` 增加“当前 head 下所有必需接缝回执 PASS”** 作为完成前置；L2 核销只做二次投影 | §4.1 |
| **R3-4 (P1)** | `SUPERSEDED` 由“L2 与 TotalMerger 自动”双方标记，违背单写者 | 回执状态**唯一写者为 TotalMerger**；L2 只依据回执投影 XINTEG 状态，不自行改写回执 | §4.1 |
| **R3-5 (P1)** | 合流后接缝失败时总工程 `main` 已含失败组合，后续组继续叠加，状态未定义 | 定义 `SEAM_FAILED` 记账：不回滚、不阻断其他无关组合流，但阻断 `declare_complete`；返工沿用现有“改版包替换 + 下游 DIRTY 复验”通道 | §4.1 |
| **R3-6 (P1)** | 新增检查与现有检查重复：`SEAM.BUILD_AND_ENTRY_SMOKE` 与 `total_verify.py:1402` 每次合流已跑的 build+smoke 重复（Godot 无头导入很慢）；`SEAM.CONTRACT.SYMBOL_CLOSURE` 与 `level1.py:334` 的 `CONTRACT.ID.CLOSED` 重叠 | 构建冒烟**复用同一 `head_tree_sha256` 下 total_verify 已产出的证据**，只补入口探针；符号闭合复用 `CONTRACT_ID_PATTERN` 与 `CONTRACT.ID.CLOSED` 实现，扩展为合并树跨模块视角 | §4.2 |
| **R3-7 (P1)** | 接缝回放场景无处安放：`scenario/v1` 只有单个 `req_id`，`scenario_policy.py:224` 会按 `req_id` 过滤；新目录 `game/tests/scenarios/seams/` 不在写域表，合流证据归因会报“无归因候选变更”（AGENTS.md §7 已知坑） | 新增 `seam_scenario/v1`（`checkpoint_id` + `req_ids[]`）与独立加载器；`seams/` 目录登记为 **L2 场景受管输出（scenario_managed）**，生产任务不可写 | §3.3 |
| **R3-8 (P1)** | `normalized_error_fingerprint` 未定义；L2 QA 语义失败每次措辞不同，若按文本哈希，计数永远到不了 2，升级机制失效 | 指纹改为结构化 **`(check_id, failure_category, failing_symbol_or_path)`**，不含自由文本；另设兜底：同一 `(scope, clause)` 不论指纹累计实质失败 ≥ 3 次即转人工 | §5.1 |
| **R3-9 (P2)** | A0 无法验证：v3 只对新项目启用，而在途 Godot 链是 v2；A0-4 把 `delta_rfc` + `delta_reconciler` 闭包改造也塞进 A0，范围再次膨胀；§7.1 引用“样例同 v2.0”但 v2.0 已被覆盖；修订表章节引用错位（§8.3/§8.4） | A0 指定**新建 HTML 小切片试点项目**作为验证载体；`delta_rfc`/`delta_reconciler` 改造移到 A1；§7.1 补回完整样例；修正章节引用 | §7.1、§9 |

### v2.0 → v2.1（二轮评审全部 6 项定稿修正）

| 序号 | v2.0 残留问题 | v2.1 定稿修正 | 章节 |
| :---: | :--- | :--- | :--- |
| **R2-1 (P0)** | 现有 L1 输出（如 `[TARGET range=0.5s~1.0s] ... 1 秒内`）不带 `direction` 与 `initial_target`，L2 取 `min` 会暗自收紧标准，取 `max` 又无调整空间；`in_band` 缺少双界定义 | **同步扩展 L1 输出标签**（兼容 `v1.2` `List[str]` 与 `extra="forbid"`）：`[TARGET target<=0.5s range=0.5s~1.0s]`；旧无 `target` 标签一律 `auto_adjustable: false` 且禁止 L2 猜测；`in_band` 第一版明确不支持自动调标 | §3.1、§3.2 |
| **R2-2 (P0)** | `SEAM.REPLAY.CROSS_MODULE` 的联合回放场景没有来源与审批路径，0-Token 编译器写不出断言，强求 100% 覆盖会逼出占位空壳 | 接缝显式分三类：**静态扫描（0-Token）/ 回放场景（L2 `ROLE_QA_INTEG` 编写 + G2 `approve_scenarios` 冻结）/ 视觉体验评审（QA/人工）**；缺已批准场景禁止用通用检查放行；A0 先跑通 1 条真实交互接缝再扩面 | §3.4、§4.2 |
| **R2-3 (P1)** | `TotalMerger` 执行并签发 `SeamVerifyReceipt`、L2 仅验签，存在 L3 自证 PASS 风险 | 新增 **L2 三层防自证校验**：强制校验 `seam_runner_code_digest`（禁止从游戏仓库加载脚本）+ 逐条审计 `check_records`（注册表/覆盖/真跑/代次/G2 场景哈希）+ 保留 `HARD` 接缝与 `QA-FINAL` 回填的 L2 独立重跑/QA 复验权 | §4.1、§4.3 |
| **R2-4 (P1)** | 权限矩阵中 `HARD` 留有自动别名特例（与“禁自动改 HARD”冲突）；`Q0` 行笔误写反；Stage A `auto_reopen_high_confidence_only` 默认开启仍有误开风险 | 彻底删除 `HARD` 一切 0-Token 自动特例（`HARD` 100% 人工）；`Q0` 修正为 **`非 core 且 P1/P2`**（对齐 `descoping.py:19, 240`）；A0/Stage A 默认 `auto_reopen_high_confidence_only: false` | §6.1、§8.2 |
| **R2-5 (P1)** | Shadow Mode 缺少定量达标门槛；`v2→v3` 迁移未做条款收紧 diff；`v3` 冻结时点与架构师回退路径未对齐；复用口径未强调依赖闭包与排除 `solo_only` | 补齐 Shadow Mode 退出硬指标（`N≥20`、一致率 `≥90%`、**误放宽率 `0%`**、负责人签批）；`v2→v3` 迁移先跑条款 diff（变严即标脏）；明确 `v3` 在 **G1+架构计划（含回退）之后、首次派发/G2 之前**冻结，回退态静态接缝直接取自 `HandoffBundle`；复用严格按依赖闭包且排除 `solo_only` | §3.4、§7.2、§8.3、§9 |
| **R2-6 (P2)** | Stage A 范围仍偏大，不利于快速跑通验证 | 从 Stage A 切出极简可施工里程碑 **A0**：L1→L2 `target_spec` + 2 个静态/冒烟接缝检查 + 1 条真实 G2 审批交互接缝端到端验证 + 全人工分诊 + 人工 `change_request/v2` | §9 |

### v1.0 → v2.0 摘要（已保留并固化）
- 失败计数按 `(scope_id, clause_id, normalized_error_fingerprint)` 三元组独立计数，0 配额 `CLARIFY` 每条款限 1 次，增设项目级自动调标总上限；
- 故障归因采用置信度分级（`INFRA` / `HIGH` / `MEDIUM` / `LOW`），承认“单测通过 ≠ 组合无责”；
- `XINTEG` 统一单写者归属（L2 定义冻结与核销、`TotalMerger` 执行、上游改版旧回执自动 `SUPERSEDED`）；
- 冲突降档与 `Q0` 彻底移出自动包络，补齐在途迁移隔离与 UI 可观测/撤回设计。

---

## 一、背景、核心痛点与设计铁律

### 1.1 当前编排层的 4 个真实缺口（代码实证）

1. **L1 验收意图被直接透传为 L3 检验标准**：`se_contracts/context.py::build_acceptance_criteria()`（L750）与 `se_contracts/release_plan.py::build_acceptance_basis()`（L134-L143）仍把 L1 原文直接冻结为任务标准；且 L1 现有 `[TARGET range=..]` 未携带比较方向与初始目标。
2. **多任务合验空壳化且爆发过晚**：
   - `orchestrator/engine.py::_activate_xintegr_locked()`（L1222-L1278）在触发任务全部 `SUCCEEDED` 后**不运行任何检查**直接置 `XINTEG-*` 为 `SUCCEEDED`（`verified_by: "orchestrator"`），`checks` 只是元数据；
   - `se_contracts/release_plan.py::l3_task_edges()`（L38-L45）把 `XINTEG-*` 从 L3 图中滤除，导致单任务开发看不到接缝约束，跨模块冲突全堆到最终 `TG-INTEG-RUNTIME` / `QA-FINAL` 爆发。
3. **缺少失败分诊与受控升级**：168 轮 Godot 真跑表明，连续不通过可能是 `NO_VERDICT`/断连、三方口径漂移、跨模块接缝错配，不能把“失败 2 次”直接等同于“降需求”。
4. **回流 L1 缺乏双向能力基线**：`orchestrator/change_request.py`（L11-L36）没有结构化输出“已验证能做到的部分”和“反复做不到的组合与能力边界”。

### 1.2 五条工程铁律

1. **先防接缝、再分诊、慎调标、留证据回 L1**：任何时候不因传输故障或未归因合验冲突而盲目降需求。
2. **单写者 + 独立复验兼得**：`integration_owner="execution"` 下 `TotalMerger` 是总工程唯一写者并负责合流工作树执行，但 L2 强制做代码摘要校验 + 逐条完整性审计 + 高风险项独立复验权，绝不沦为“L3 自证 PASS”。
3. **L2 绝不猜测 L1 初始目标**：没有 L1 显式给出的方向与初始目标值，绝不私自取 `min` 收紧或取 `max` 放宽。
4. **0-Token 守卫不靠模型自觉**：不变量、权限矩阵、双配额上限、场景哈希绑定全部由确定性代码强制执行。
5. **先小闭环（A0）、后扩面（A1~A2）、再影子对账（B2）、最后才开自动（B3）**。

---

## 二、总体架构与闭环流程

```mermaid
flowchart TD
    L1["L1 冻结交接包 handoff/v1.2<br/>(四张纯需求表 + HARD / TARGET range=a~b target<=x / ADVISORY)"]
    --> G1["G1 确认引擎 + 架构规划 (含确定性回退)"]
    --> COMP["L2 AcceptanceCompiler<br/>编译两级契约 + 6 条 0-Token 不变量"]

    COMP --> TC["单任务契约 task_clauses<br/>(附只读接缝约束 seam_constraints_readonly)"]
    COMP --> SC["三类接缝契约 seam_clauses<br/>(静态扫描 / G2 冻结回放场景 / QA 评审)"]

    TC --> G2["G2 approve_scenarios (含单任务 + 接缝回放场景)<br/>冻结 acceptance_basis/v3 (仅新项目启用)"]
    SC --> G2

    G2 --> L3["L3 执行层生产 + TotalMerger 增量合流"]
    L3 --> SEAMRUN["TotalMerger 在隔离工作树执行受信任 seam_runner<br/>产出 SeamVerifyReceipt (含 runner 源码摘要 + head_tree_sha256)"]

    SEAMRUN --> L3GATE["L3 TotalMerger _completion_blockers 校验 total_seam_receipts 全部 PASS<br/>(失败记台账 FAILED，不改包 MERGED 态，阻断 declare_complete)"]
    L3GATE --> L2AUD{"L2 三层防自证核销<br/>(受信任摘要列表/逐条审计/HARD回放强制独立重跑)"}
    L2AUD -->|全部通过| DONE["投影 XINTEG=SUCCEEDED → QA-FINAL(含 run_*_entry 终局门) → RELEASED"]
    L2AUD -->|NO_VERDICT / 传输断连| INFRA["重试 / 切备用模型 (不计实质失败)"]
    INFRA --> L3

    L2AUD -->|实质失败| LOC["L2 FaultLocalizer 置信度分级归因<br/>HIGH / MEDIUM / LOW"]

    LOC -->|A0/Stage A 默认全人工分诊<br/>(HIGH 自动重开默认关)| HUMAN1["输出 suspect_set + seam_pair + 最小复现证据<br/>交人工 / L2 QA 裁决 (指定重开组或联调胶水)"]
    HUMAN1 -->|精准重开责任组| L3
    HUMAN1 -->|确认需改 L1 需求| CRV2["导出双向能力回执单 change_request/v2<br/>(能做到清单 + 做不到清单 + 能力边界)"]

    LOC -.->|【Stage B】同一 (scope, clause, fingerprint) 实质失败 ≥ 2| CCR["L3 提交 CCR 证据包<br/>进入 AWAITING_CCR_DECISION"]
    CCR -.-> GOV{"L2 AcceptanceGovernor<br/>先 Shadow Mode (N≥50, 一致率≥90%, 误放宽0%)<br/>达标并签批后才可显式开自动包络"}
    GOV -.->|权限矩阵允许 + 双上限未满| ADJ["包络内受控单步调标 (不碰 HARD/Q0/冲突降档)<br/>写 auto_approver · 契约升版 · 旧报告作废"]
    ADJ -.-> L3
    GOV -.->|触碰 HARD / 越界 / 配额耗尽| CRV2

    CRV2 --> L1RFC["L1 Delta RFC 最小化修订<br/>保留 proven_capabilities · 产出 diff_summary.yaml"]
    L1RFC --> DELTA["L2 DeltaReconciler 按依赖闭包增量标脏<br/>闭包外已 merged/seam_verified 产物复用"]
    DELTA --> COMP
```

---

## 三、核心设计一：L1→L2 目标传递与两级验收契约编译

### 3.1 L1 验收意图输出微调（修复 R2-1 / P0-1，零破坏 `v1.2`）

保持 `layer1-handoff/v1.2` 四张纯需求表的 `acceptance_criteria: List[str]` 与 `extra="forbid"` **100% 不变**，仅同步扩展 `deliberation/step3_tree_fill.py` 的标签书写与归一化规则：

- **`[HARD]`**：不可退让的硬底线（同现行约定）。
- **`[TARGET range=MIN~MAX target<=V]` 或 `[TARGET range=MIN~MAX target>=V]`**（**`target` 必须写在 `range` 之后**）：
  - `target<=V`：显式声明 `direction = "upper_bound"`（越小越好，当前初始验收目标 `actual <= V`）；
  - `target>=V`：显式声明 `direction = "lower_bound"`（越大越好，当前初始验收目标 `actual >= V`）；
  - `range=MIN~MAX`：显式声明 L1 预授权包络 `authorized_envelope = [MIN, MAX]`，且 L1 归一化阶段确定性校验 `MIN <= V <= MAX`、单位一致；
  - **推荐标准示例**：
    - `[ART-001-AC1][TARGET range=0.5s~1.0s target<=0.5s] 四档视觉差异在 1280×720 缩略尺度下初始目标 0.5s 内可肉眼区分（L1 授权最宽不超过 1.0s）。`
    - `[AUD-002-AC1][TARGET range=80ms~150ms target<=80ms] 警示触发时 BGM 初始目标 80ms 内压低（L1 授权最宽不超过 150ms）。`
    - `[SYS-003-AC1][TARGET range=45fps~60fps target>=55fps] 常规场景帧率初始目标不低于 55fps（L1 授权最低不低于 45fps）。`
  - **为什么顺序必须是 `range` 在前（R3-1，源码实证）**：现有 `_AC_STRENGTH_TAG_RE`（`deliberation/step3_tree_fill.py:91`）为 `^\[(HARD|ADVISORY|TARGET)(?:\s+range\s*=\s*([^\]]+))?\]`，匹配失败时 `normalize_acceptance_criteria()`（L124-L125）直接兜底为 `[HARD]`。若写成 `[TARGET target<=V range=...]`，旧解析器会**静默把它升级为 HARD** 且把原标签残留在正文里；而 `[TARGET range=MIN~MAX target<=V]` 会被旧正则整体捕获为 range 原样保留——旧 L1 代码、旧测试 `tests/test_l1_acceptance_intent.py:20` 与旧 L2 读者全部不受影响。新解析器（`se_contracts/acceptance_contract.py`）再从 range 原文尾部确定性拆出 `target(<=|>=)V`。
  - **发布顺序**：先合入能识别两种写法的 L2 新解析器，再让 L1 开始输出带 `target` 的新标签，避免出现“L1 新、L2 旧”的窗口。
- **`[ADVISORY]`**：可裁剪的打磨建议（同现行约定）。
- **无 `target` 的旧式 `[TARGET range=MIN~MAX]` / `[TARGET]` / 无标签历史条目**：
  - 全部 100% 合法兼容解析，**但 L2 绝不自行猜测 `initial_target` 或 `direction`**！
  - 无标签条目兜底 `strength = "HARD"`；缺 `target<=`/`target>=` 的 `TARGET` 条目强制标记 `auto_adjustable = false`，原样保留 L1 文本作为判定陈述，若需调标必须由人工先确认 `(direction, initial_target)`。

### 3.2 结构化 `target_spec` 与守卫规则（修复 R2-1）

共享模块 `se_contracts/acceptance_contract.py` 将上述标签确定性解析为：

```yaml
target_spec:
  direction: "upper_bound"          # upper_bound (actual <= active_threshold)
                                    # | lower_bound (actual >= active_threshold)
                                    # 注：in_band 第一版不支持自动调标，一律 auto_adjustable=false
  unit: "ms"
  authorized_envelope:              # L1 原始 range，永不修改（防累加漂移）
    min: 80
    max: 150
    raw: "80ms~150ms"
  initial_target: 80                # 必须显式来自 L1 target<= / target>=，绝不靠 L2 猜
  active_threshold: 80              # 当前实际用于验收判定的阈值；首次编译等于 initial_target
  max_step_ratio: 0.5               # 单次包络内调标最多消耗剩余松弛量的 50%
  measurement:                      # R3-2：数值从哪里来（没有就不能自动调标）
    probe_check_id: "AUD.DUCKING.LATENCY_MS"  # 必须是 check_registry 已注册、输出数值的确定性探针
    value_field: "evidence.measured_value"
    unit: "ms"
  auto_adjustable: true             # 仅当 direction/initial_target/min/max/unit 合法、非 in_band、且 measurement.probe_check_id 已注册时为 true
```

> **R3-2 数值来源约束**：现有 `CheckEvidenceRecord`（`se_contracts/schemas.py:552`）只有 `PASS/FAIL/NOT_RUN/NOT_APPLICABLE`，没有数值字段。因此 `IN_ENVELOPE_TARGET` 只对**绑定了已注册数值探针**（在 `evidence.measured_value` 中输出实测值）的条款开放；“肉眼可区分”“手感顺滑”这类无法机测的 TARGET（如 `ART-001-AC1`），即使 L1 写了 `target<=`，也一律 `auto_adjustable=false`、`check_type=qa_rubric`，交 L2 QA / 人工判定。A0 不新增数值探针，只建立字段与守卫；首个数值探针（如帧率、音频压低延迟）在 A1 评估后再加。
>
> **R4-6 阈值与 G2 场景字节解耦铁律**：为避免 Stage B 包络内调整 `active_threshold` 与“G2 冻结场景字节不可篡改”直接冲突，自 A1/A2 起强制约定——**G2 冻结的场景文件只声明输入、探针和阈值引用键（如 `threshold_ref: "AC-AUD-002-01.active_threshold"`），严禁把可变数值 `active_threshold` 硬编码进场景字节**；实际阈值仅存于 `acceptance_contract/v1`（由 `acceptance_basis_sha256` 保护），执行时由 runner/守卫动态读取当前 `active_threshold` 判分。

**受控调标示例（完全自洽且机测可落）**：
- L1 输出：`[AUD-002-AC1][TARGET range=80ms~150ms target<=80ms]`，绑定探针 `AUD.DUCKING.LATENCY_MS` → `initial_target=80ms`，`active_threshold=80ms`，`authorized_envelope=[80ms, 150ms]`。
- 若探针实测 `72ms`：`72 <= 80` → **PASS**。
- 若探针实测 `95ms`：`95 > 80`（未达当前生效阈值 `80ms`，但位于授权包络 `[80ms, 150ms]` 内）→ 判 **FAIL**，要求 L3 优化实现。
- 若同一条款经 2 次实质优化后仍稳定在 `95ms`（满足触发条件：实测未过 `active_threshold` 但落在 `authorized_envelope` 内）：单步最大松弛 `80 + (150 - 80) * 0.5 = 115ms`，允许将 `active_threshold` 调至 `115ms`（**绝不机械跳至 `150ms`**）；若实测为 `180ms`（超出 `150ms`），则属于越界，禁止包络调标，直转人工或回流 L1。

### 3.3 两级契约 Schema：`acceptance_contract/v1`

- **冻结时点（修复 R2-5）**：在 **G1 引擎确认 + `architecture_plan` 产出（含确定性回退）之后、首次 E1 派发与 G2 `approve_scenarios` 之前**，由 `orchestrator/acceptance_compiler.py` 编译生成并冻结进 `acceptance-basis/v3`。
- **单任务条款（`task_clauses`）**：每条含 `clause_id`、`task_id`、`source_req_id`、`source_ac_id`、`source_text`、`observable_statement`、`strength`、`target_spec`、`check_type`、`registered_check_id`、`check_ref`、`evidence_required`、`status`、`adjustment_count`、`clarify_free_used`。
- **跨任务接缝条款（`seam_clauses`）**：显式区分为 3 种 `seam_tier`：

| `seam_tier` | 含义与来源 | 执行方式 | 审批与绑定 |
| :--- | :--- | :--- | :--- |
| **`static_scan`** | 跨模块 `ST_*/EVT_*/IN_*` 闭合、跨工种资产索引绑定、合并树构建与入口探针（**直接从 `HandoffBundle` 确定性推导，不依赖 LLM 架构师**） | `se_contracts/seam_runner.py` 确定性扫描 | 随 `acceptance-basis/v3` 冻结；零场景编写成本 |
| **`replay_scenario`** | `system_interaction_matrix` 跨系统并发仲裁与跨模块状态联动 | `SEAM.REPLAY.CROSS_MODULE` 运行真实回放场景 | **由 L2 独立角色 `ROLE_QA_INTEG`（或 A0 试点手工）编写到 `game/tests/scenarios/seams/<checkpoint_id>/`，必须经 G2 `approve_scenarios` 审批并冻结字节 `sha256`**（格式与归属见下方 R3-7 说明） |
| **`qa_rubric`** | 跨模块叠加 UI 信息预算/遮挡、视觉辨识度、听感/手感体验 | L2 独立 QA（`ROLE_QA_INTEG`）或人工抽检 | 显式标注 `manual_or_qa`，**绝不伪装成确定性脚本** |

**接缝回放场景的格式与归属（R3-7，源码实证）**：
- 现有 `scenario/v1` 只有单个 `req_id` 字段，`se_contracts/scenario_policy.py:224` 会按 `req_id` 过滤场景，跨两个 SYS 的联合场景放进去会被丢弃或误判。因此新增 **`seam_scenario/v1`**：在 `scenario/v1` 基础上把 `req_id` 换成 `checkpoint_id` + `req_ids[]`（≥ 2 个），`covers` 指向 `seam_id`；由独立加载器 `load_seam_scenarios()` 读取，**不进入**现有按 `req_id` 的加载路径，避免干扰现有 SYS 场景。
- `game/tests/scenarios/seams/` 登记为 **L2 场景受管输出（与现有 `scenario_managed` 同一归因类别）**：任何生产任务写域都不包含该目录；合流证据归因按受管输出处理，避免触发 AGENTS.md §7 已知的“无归因候选变更”发布阻断。
- 场景文件进入现有 G2 `approve_scenarios` 的 `manifest_sha256` 清单，和单任务场景走同一审批动作，不新增审批入口。

### 3.4 6 条 0-Token 编译不变量（防空壳、防回退死锁）

1. **单任务覆盖闭合**：L1 四表每条未裁剪 AC 至少映射 1 条 `task_clauses`。
2. **静态接缝 100% 覆盖闭合（含架构师回退路径）**：无论 `ROLE_DAG_ARCHITECT` 是否成功或走确定性回退，直接由 `HandoffBundle` 推导出的全部跨模块 `ST_*/EVT_*` 消费边、资产绑定与 `real-entry/v1` 入口，必须 100% 覆盖对应的 `static_scan` 接缝条款；不会因缺少 LLM `cross_links` 而死锁新项目。
3. **回放接缝禁止空壳放行（修复 R2-2）**：任何 `seam_tier == "replay_scenario"` 的条款，必须绑定至少 1 个**真实存在且经 G2 `approve_scenarios` 批准冻结字节哈希的场景文件**；若缺少已批准场景文件，G2 派发门直接阻断（A0 阶段除明确纳入试点的 1 条交互接缝外，其余交互接缝显式标 `deferred_manual_g4`，绝不挂通用空壳假装覆盖）。
4. **强度不降级**：`clause.strength` 严格等于 L1 源强度；历史无标签按 `HARD`。
5. **包络不越界、不猜测且须有数值探针**：任何 `auto_adjustable == true` 的条款必须源自 L1 显式 `target<=`/`target>=`、绑定已注册数值探针 `measurement.probe_check_id`，且 `active_threshold` 严格落于 `authorized_envelope` 内。
6. **不绕过场景审批与发布硬门**：不删减 `real-entry/v1`；单任务上下文自动附带 `seam_constraints_readonly`，让生产者开工前就看到合验约束。

---

## 四、核心设计二：真实 `XINTEG` 接缝执行、防自证核销与分级归因

### 4.1 统一单写者执行 + L2 三层防自证核销（修复 R2-3 / P1-3）

彻底消除 `orchestrator/engine.py::_activate_xintegr_locked()`（L1222-L1278）“无检查直接置 `SUCCEEDED`”的空壳行为：

1. **执行归属（总工程唯一写者）**：
   - 已发布计划（`release_plan.publish_plan`）新增 `seam_checkpoints` 列表（`checkpoint_id`、`trigger_groups`、`seam_clause_ids`、`required: true`），使 L3 能看到接缝检查点——这是对现有 `l3_task_edges()` 只过滤 XINTEG 任务边的补充，**不把 XINTEG 作为任务派给 L3**；
   - 在默认 `integration_owner="execution"` 下，每当一个组在 `TotalMerger` 合入 `main` 后，检测 `seam_checkpoints` 中 `trigger_groups` 已全部 `MERGED` 的检查点，在 `TotalMerger` 的隔离 `verify_worktrees/` 中运行受信任底座模块 `se_contracts/seam_runner.py`；
   - *(legacy `integration_owner="orchestrator"` 模式由 L2 `e8_receiver` 在隔离工作树调用同一 `se_contracts/seam_runner.py`，行为同构无双写)*；
   - 执行完成后产出 **`SeamVerifyReceipt`**（绑定 `checkpoint_id`、`run_id`、`head_tree_sha256`、`acceptance_basis_sha256`、`group_revisions`、`seam_runner_code_digest`、`scenario_digests`、`check_records`、`verdict`）。
2. **L2 三层防自证校验（缺一不可，杜绝 L3 自证 PASS）**：
   - **第一层 · 受信任代码与模板核验**：L2 校验 `receipt.seam_runner_code_digest` 属于 `acceptance_basis/v3.trusted_seam_runner_digests`（冻结时写入的允许列表，而不是“与 L2 本机源码相等”——远程部署时 L2/L3 代码版本可能短暂不一致，直接比本机会误拒）。执行器必须来自已安装的受信任 `se_contracts/seam_runner.py`，**严禁加载游戏工程内生产者可写的脚本**；回放/冒烟工具必须经引擎插件受管模板刷新；
   - **威胁模型说明**：这一层防的是“生产者（LLM 产物）篡改或伪造检查脚本”，而不是“L3 进程本身作恶”——L3 是受信任代码，回执本身走现有 `exec-protocol/v2` HMAC 信封。对 L3 执行环境自身缺陷的防护靠第三层独立复验；
   - **第二层 · 逐条完整性审计**：L2 除验签和比对 `head_tree_sha256` / `acceptance_basis_sha256` 外，逐条核对 `check_records`：
     - 每一条属于该检查点的 `seam_clauses` 都有对应记录；
     - 每个 `check_id` 命中冻结注册表且版本一致；
     - 零 `FAIL` / `NOT_RUN`，真跑模式下全部 `run_mode == "REAL"`；
     - `run_id` 与各涉及组的最新 `group_revision` 匹配；
     - `replay_scenario` 类记录的 `scenario_sha256` 逐字节匹配 G2 批准清单；
   - **第三层 · `HARD` 接缝 L2 强制独立复跑与取树契约（R4-4 + R5-5，非可选、非回调 L3）**：
     - **触发时机与覆盖率**：对于包含 **`HARD` 类 `replay_scenario`** 的接缝，在 L2 执行 `AWAITING_RELEASE → RELEASED` 投影前，**L2 必须**对最终 `head_tree_sha256` 独立重跑一次并核对结论一致（`HARD` 抽检率 = **100%**；非 `HARD` 接缝可配置确定性抽检率）；涉及 `qa_rubric` 的高风险接缝同时交 `ROLE_QA_INTEG` 独立复审。
     - **最终树获取方式（同机 / 跨机双模明确）**：
       - **同机/共享盘部署**：L2 从 `FinalDelivery.repo_path` + `head_commit` 只读检出（`git archive` 或独立只读 worktree）到 **L2 自有临时目录**，并独立复算验证树哈希 `== FinalDelivery.head_tree`；
       - **跨机/远程部署**：L3 在产出 `FinalDelivery` 时用确定性 `git archive --format=tar <head_commit>` 打包树快照写入共享 **`ArtifactBlobStore`**（或暴露 HMAC 鉴权只读端点 `GET /api/total/<project>/<spec>/tree-archive?head_commit=...`），在 `FinalDelivery` 附带 `tree_archive_ref` 与 `tree_archive_sha256`；L2 拉取解压至自有隔离目录并独立校验 `tree_archive_sha256` 与树内容摘要。
     - **真正独立执行**：L2 **严禁**回调 L3 接口重跑，而是直接调用 **L2 本机安装的 `se_contracts/seam_runner.py`**（先校验本机 `seam_runner_code_digest` 位于 `acceptance_basis/v3.trusted_seam_runner_digests`），注入 **L2 本地保存的 G2 冻结 `seam_scenario/v1` 原文**与引擎受管插件模板执行。
     - **冲突处置**：若 L3 回执为 `PASS` 而 L2 独立复跑为 `FAIL`，L2 **立即拒绝投影 `RELEASED`**，返回错误码 `ERR_L2_SEAM_RERUN_DISAGREEMENT`，并保存双方 `check_records` 对照证据供审计。
3. **独立接缝回执台账、两阶段崩溃安全提交、全量 head 失效与幂等（R4-2 + R5-2，严格对齐 `total_merger.py`）**：
   - **绝不污染现有枚举**：`TotalPackageStatus`（`integration.py:200`）与 `TotalIntegrationState`（`integration.py:190`）**均不新增 `SEAM_FAILED`**。已合入的包保持 `MERGED`，`trigger_groups` 仍只看包状态，不干扰下游 `DIRTY` 传播。
   - **SQLite 独立台账表 `total_seam_receipts`**：落入 `execution_plane/total_store.py` 管理的 `execution.sqlite3`（共享 WAL 与写入锁）：
     - **环境配置摘要 `runner_env_digest`**：`= sha256(seam_runner_code_digest, build_smoke_config_sha256, harness_template_version, engine_toolchain_version)`；
     - **幂等主键（含环境摘要，修复 R5-2）**：`(project_id, spec_version, checkpoint_id, head_tree_sha256, acceptance_basis_sha256, runner_env_digest)`——只要代码、构建配置、harness 模板或引擎工具链任一变化，主键即变化，**绝不误复用旧 `PASS`**；
     - **独立状态枚举 `SeamReceiptStatus`**：`PENDING` / `PASS` / `FAILED` / `SUPERSEDED`（完整 Schema 见 §4.4）；
     - 原始 JSON 证据落盘 `<state_root>/total_integration/<project>/<spec>/seam_evidence/<receipt_id>.json`，重启不丢失。
   - **两阶段意图提交与崩溃恢复（严格匹配 `total_merger.py:1624, 1751, 3198`）**：
     - Git 快进与 SQLite 无法放进同一物理事务，因此严格采用 **“先写意图 → 再 Git 快进 → 后单一 SQLite 事务落账 → 崩溃走 `reconcile()` 重放”**：
       1. **阶段 1（校验通过、Git 快进前）**：写入包 `promotion_pending = True`（复用现有意图字段）；
       2. **阶段 2（Git 快进）**：`publish_candidate` / `update-ref` 将 `main` 快进至 `new_head_commit`（`new_head_tree`）；
       3. **阶段 3（快进后单一 SQLite 事务）**：原子执行 4 步：① `total_packages.status = MERGED, promotion_pending = False`；② 同步 `total_integration.head_commit/head_tree`；③ **将旧 head 下所有 `head_tree_sha256 != new_head_tree` 且状态 ∈ `{PENDING, PASS, FAILED}` 的台账行全部置为 `SUPERSEDED`**（彻底杜绝旧 head 残留可误读的 `PASS`）；④ 为 `new_head_tree` + 当前 `runner_env_digest` 下全部就绪检查点 `INSERT OR IGNORE` `status = PENDING` 的新台账行；
       4. **崩溃恢复（挂入 `TotalMerger.reconcile()`，`total_merger.py:3198-3202`）**：
          - 若在阶段 2 与阶段 3 之间崩溃：`reconcile()` 现有 `is_ancestor(candidate_commit, head_commit)` 分支触发 `_publish_pending()`，重放阶段 3 的完整 SQLite 事务，不留“Git 已快进但台账没建”的窗口；
          - 若在阶段 3 后、`seam_runner` 完成前崩溃：重启后 `run_pending_seams()` 扫描当前 `head_tree_sha256` + 当前 `runner_env_digest` 下缺失或仍为 `PENDING` 的检查点并幂等补跑；同时所有台账查询与 `_completion_blockers()` 强制加 `head_tree_sha256 == current_head_tree AND runner_env_digest == current_runner_env_digest` 条件。
   - **幂等性**：对同一主键重复触发时，若已存在 `PASS` 行（且匹配当前 `runner_env_digest`）直接复用返回；仅 `PENDING` 或显式对 `FAILED` 重试（递增 `attempt`）才重新执行。
   - **回传 L2 通道**：沿用 HMAC 签名的 `exec-protocol/v2`：在 `execution_status_report` 与 `QA-FINAL`/完成交付报告中附带当前 head 的 `seam_receipts[]` 摘要，完整大体积原始证据经 `ArtifactBlobStore` 或 `GET /api/total/<project>/<spec>/seam-receipts` 拉取；L2 只按最新回执投影 `XINTEG-*` 状态（`PENDING`/`SUCCEEDED`/`FAILED`），不改写台账。
4. **L3 完成门（R3-3，关键）**：在 **`TotalMerger._completion_blockers()`（`total_merger.py:1975`）新增阻断项 `seam_receipts_missing_or_failed`**：校验 `total_seam_receipts` 中当前 `head_tree_sha256` + 当前 `runner_env_digest` 下，每个 `required` 接缝检查点都存在 `status == "PASS"` 的行，否则同时阻断 `declare_complete`（`:2038`）与 `run_qa_final`（`:2471`）。L2 的三层核销（含 `HARD` 强制复跑）为第二道关。
5. **接缝 `FAILED` 后的完整恢复闭环（R5-1，复用现有 `reject_total`，不新造机制）**：
   - 接缝失败时，仅在 `total_seam_receipts` 写入 `status = FAILED`，**不回滚**已合入的单组提交、不改包的 `MERGED` 状态、不阻断其他无关组合流，但 `declare_complete` / `run_qa_final` 被第 4 条持续阻断。
   - **端到端恢复链路（明确角色、动作与跨层通道）**：
     1. **发现与上报**：`TotalMerger` 写 `total_seam_receipts.status = FAILED` → 发射 `EVENT_SEAM_VERIFY_FAILED` → 通过 `exec-protocol/v2` 的 `execution_status_report` 将失败 `SeamVerifyReceipt` 与 `check_records` 上报 L2；
     2. **判定责任组**：A0a/A0b 由人类操作者/导演审阅失败回执确定责任组（`rejected_group_ids` 或 `rejected_task_ids`）；A2 起由 `FaultLocalizer` 提供置信度建议；
     3. **重开责任组（复用既有入口）**：调用现有 **`reject_total`**（`execution_plane/service.py:3433-3442, 3559-3577`，携带 `rejected_by`、`audit_id`、`reason`、`evidence` + 显式 `rejected_group_ids` / `rejected_task_ids`；已核实 `total_merger.py:3142` 允许在 `COLLECTING`/`REWORK` 态执行，仅禁止 `RELEASED`）→ 经 `reject_release(..., scoped=True)` 仅重开指定责任组 → 同步回 L2 自动重派；
     4. **新包合流与恢复**：责任组提交改版包 → 替换提交（阶段 1~3 将旧 head 全部回执置 `SUPERSEDED`、新 head 建 `PENDING`）→ 下游已合流组标 `DIRTY` 复验清脏 → 新 head 跑 `seam_runner` 生成 `PASS` 回执 → `_completion_blockers()` 自动解除；
     5. **连续失败上限与升级（R5-6）**：按 `(checkpoint_id, acceptance_basis_sha256)` 累计接缝返工轮次 `rework_attempt`。达到阈值 **`max_seam_rework_attempts = 2`**（或人工无法唯一判定责任组）时，触发错误码 `ERR_SEAM_REWORK_LIMIT_REACHED` 并挂起人工升级面板，允许直接导出 `change_request/v2` 回流 L1。

### 4.2 接缝检查渐进清单（先 A0a 静态最小集，后 A0b → A1~A2 扩面）

| 检查 ID | 所属 `seam_tier` | 落地阶段 | 检查内容 |
| :--- | :--- | :---: | :--- |
| **`SEAM.CONTRACT.SYMBOL_CLOSURE`** | `static_scan` | **A0a** | 扫描合并树与 `game/src/generated/*.json`，校验跨模块 `ST_*/EVT_*/IN_*` 声明、引用与状态枚举值闭合无冲突。**复用** `se_contracts/context.py` 的 `CONTRACT_ID_PATTERN` 与 `level1.py:334` `CONTRACT.ID.CLOSED` 的实现，只把检查视角从“单任务产物”扩展到“合并树跨模块”，不另写一套符号规则 |
| **`SEAM.BUILD_AND_ENTRY_STATIC`** | `static_scan` | **A0a** | **严格限定为构建冒烟复用 + 静态入口契约预检（R4-3 + R5-4）**：<br>1）**`trigger_groups` 硬规则（R5-4）**：本检查点的 `trigger_groups` **必须包含入口生产组**（`TG-BOOTSTRAP-TECH` + `TG-INTEG-RUNTIME`，或绑定到“全部必需组已合流”的最终静态检查点），严禁挂在不含入口文件的早期业务组上误报假失败（由 `AcceptanceCompiler` 0-Token 校验）；<br>2）**构建冒烟复用**：缓存键与 `runner_env_digest` 绑定 **`(head_tree_sha256, build_smoke_config_sha256, harness_template_version, engine_toolchain_version)`**（R4-6），命中则复用 `total_verify.py:1402` 已有结果，未命中才重跑；<br>3）**静态入口预检**：**仅调用** `se_contracts/entry_contract.py` 的 `check_html_entry_contract` / `check_godot_entry_contract` 校验入口节点与合法状态词表；<br>4）**绝不在接缝阶段运行完整终局门**：真实浏览器点击/Godot 无头通关（`run_html_entry` / `run_godot_entry`，断言 `playing → won`）**严格保留在 `QA-FINAL`** |
| **`SEAM.REPLAY.CROSS_MODULE`** | `replay_scenario` | **A0b（1 条真实接缝试点）→ A1（全量）** | 仅运行 G2 批准冻结的 `seam_scenario/v1` 跨模块联合回放场景（`game/tests/scenarios/seams/<checkpoint_id>/`），校验多系统联动与同帧仲裁；`HARD` 接缝在发布投影前由 L2 强制独立重跑 |
| **`SEAM.ASSET.INDEX_BINDING`** | `static_scan` | **A1** | 校验叙事/美术/音频资产索引与 `SYS` 状态/事件的跨表绑定文件真实存在且非空 |
| **`SEAM.QA.VISUAL_UX_COMPOSITION`** | `qa_rubric` | **A2** | 交 L2 独立 QA 或人工审阅跨模块叠加 UI 信息预算、热区遮挡与视觉区分度 |

### 4.3 置信度分级的故障归因器（`FaultLocalizer`）

输出 `fault_diagnosis/v1`，含 `attribution_confidence`（`INFRA` / `HIGH` / `MEDIUM` / `LOW`）、`solo_passed_tasks`（仅作单测基线记录，**不代表集成无责**）、`suspect_tasks`、`suspect_groups`、`seam_pair` 与原始证据链：

- **`INFRA`**：`NO_VERDICT`、断连、沙箱异常 → 重试/换模型，**不计实质失败**；
- **`HIGH`**：仅限机器级无歧义技术错（单一任务独占写域内的编译/语法/导入错误、单一 `owner_req` 声明符号缺失、资产索引缺失文件且写域唯一）→ **A0/Stage A 默认也先交人工确认**（`auto_reopen_high_confidence_only: false`），确认后再 Scoped Reopen 责任组；
- **`MEDIUM` / `LOW`**：双模块交互冲突（单测均通过但组合冲突）或无单一文件路径的视觉/UI/体验 QA 失败 → **绝不自动挑单个责任组打回**，完整呈现 `suspect_tasks + seam_pair + 最小复现证据` 交 L2 QA 或人工分诊（决定重开 `TG-INTEG-RUNTIME` 联调胶水还是指定责任组）。

### 4.4 冻结接口契约：`SeamVerifyReceipt`、状态机与错误码（A0a-0 优先冻结，修复 R5-6）

为避免 A0a 跨 6 个模块编码时出现契约漂移，**A0a-0 必须先在 `se_contracts/acceptance_contract.py` 中冻结以下 3 项定义**，各模块严格面向同一冻结接口实现：

1. **`SeamVerifyReceipt` 最小 Schema（`schema_version: "seam_verify_receipt/v1"`）**：
   ```json
   {
     "schema_version": "seam_verify_receipt/v1",
     "receipt_id": "seam-rec-<sha[:16]>",
     "project_id": "example-game",
     "spec_version": "v1.0.0",
     "checkpoint_id": "XINTEG-STATIC-01",
     "head_commit": "<git_commit_sha>",
     "head_tree_sha256": "<git_tree_sha>",
     "acceptance_basis_sha256": "<basis_v3_sha256>",
     "runner_env_digest": "<sha256(runner_code, build_cfg, harness_ver, toolchain_ver)>",
     "seam_runner_code_digest": "<sha256_of_seam_runner_py>",
     "group_revisions": {"TG-BOOTSTRAP-TECH": 1, "TG-GDD-M01": 2},
     "scenario_digests": {"game/tests/scenarios/seams/xinteg-01/s01.yaml": "<sha256>"},
     "status": "PASS",
     "verdict": "PASS",
     "attempt": 1,
     "rework_attempt": 0,
     "check_records": [
       {
         "seam_id": "SEAM-XINTEG-01-01",
         "check_id": "SEAM.CONTRACT.SYMBOL_CLOSURE",
         "check_version": "orch-check/1.0.0",
         "run_mode": "REAL",
         "result": "PASS",
         "evidence": {"checked_files": 12, "violations": []}
       }
     ],
     "evidence_archive_path": "seam_evidence/seam-rec-xxxx.json",
     "verified_at": "2026-12-21T15:00:00Z"
   }
   ```
2. **台账状态机（`SeamReceiptStatus`）**：
   - `PENDING → PASS | FAILED`（`seam_runner` 执行完成写入）；
   - `FAILED → PENDING`（显式重试当前 head，递增 `attempt`）；
   - `PENDING | PASS | FAILED → SUPERSEDED`（任意新 `head_tree_sha256` 在阶段 3 单事务中将全部旧 head 行置为 `SUPERSEDED`；终态不可逆）。
3. **冻结错误码表**：
   - `ERR_SEAM_RECEIPTS_MISSING_OR_FAILED`：L3 `_completion_blockers()` 检测到当前 head + 当前 `runner_env_digest` 下缺少必需 `PASS` 回执；
   - `ERR_SEAM_RUNNER_DIGEST_UNTRUSTED`：L2 核销发现 `seam_runner_code_digest` 不在 `trusted_seam_runner_digests` 允许列表；
   - `ERR_SEAM_RECEIPT_INCOMPLETE`：`check_records` 漏覆盖 `seam_clauses`、含 `FAIL`/`NOT_RUN`、`check_id` 未注册或真跑出现 `MOCK`；
   - `ERR_SEAM_SCENARIO_DIGEST_MISMATCH`：`scenario_digests` 与 G2 冻结清单字节不一致；
   - `ERR_L2_SEAM_RERUN_DISAGREEMENT`：L3 回执宣称 `PASS` 但 L2 独立只读复跑得到 `FAIL`（拒绝投影 `RELEASED`）；
   - `ERR_SEAM_REWORK_LIMIT_REACHED`：同一检查点经 `max_seam_rework_attempts`（默认 2）轮 `reject_total` 返工后仍失败，挂起人工升级/导出 `change_request/v2`。

---

## 五、核心设计三：精确失败计数与 CCR 协议（Stage B 启用）

### 5.1 严格的“失败 2 次”三元组计数口径

1. **计数主键**：按 **`(scope_id, clause_id, normalized_error_fingerprint)`** 独立累加 `substantive_fail_count`（`AC-1` 错 1 次 + `AC-2` 错 1 次各自为 `1`，不会凑成 `2`）。
   - **指纹定义与前置 Schema（R3-8 + R4-1，源码实证）**：
     - `normalized_error_fingerprint = sha256(check_id, failure_category, failing_symbol_or_path)`，**不包含任何自由文本**；
     - **前置改造（Stage B P0）**：当前 `VerifyFinding`（`se_contracts/schemas.py:542`）尚无 `failure_category` 与 `failing_symbol_or_path`。在 Stage B 启动前，先为 `VerifyFinding` 增加两个可选结构化字段：
       - `failure_category: Optional[Literal["SCENARIO_ASSERT", "CONTRACT_SYMBOL", "WRITE_SCOPE", "BUILD_OR_IMPORT", "ENTRY_CONTRACT", "UI_OCCLUSION", "STATE_INDISTINCT", "AUDIO_TIMING_OR_CLIP", "NARRATIVE_TONE", "OTHER"]] = None`；
       - `failing_symbol_or_path: Optional[str] = None`；
       并同步升级 `se_contracts/level2_qa.py` 的输出格式与归一化逻辑（L1 确定性检查由代码直接填充）；
     - **任一字段缺失或非法时的安全降级（R4-1 + R5-3）**：
       - **三元完整性硬规则**：只有当 `check_id`、`failure_category`（命中上述枚举）、`failing_symbol_or_path`（规范化文件路径/契约符号/条款 ID，禁止自由文本）**三个字段全部非空且合法**时，才生成可用于触发自动 CCR 的结构化指纹；
       - **缺任意字段一律不进自动 CCR**：无论缺失的是 `failure_category`、`failing_symbol_or_path` 还是 `defect_type`，均严禁从自由文本 `evidence` 猜类别——先将 `defect_type` 归一化为固定枚举 `IMPLEMENTATION | REQUIREMENT_DEFECT | UNKNOWN`（丢弃自由文本），降级指纹 `sha256(check_id, normalized_defect_type)` **仅写入审计日志，明确不累加自动 CCR 计数**（仍由下方“同一 `(scope, clause)` 累计实质失败 ≥ 3 次强制转人工”兜底）。
   - **兜底计数**：同一 `(scope_id, clause_id)` 不论指纹，累计实质失败 ≥ 3 次即强制转人工分诊，防止指纹抖动或降级回执导致永远不升级。
2. **仅计实质失败**：排除 `NO_VERDICT`、断连、超时重试、升版排空取消。
3. **清零条件**：仅当该 `(scope_id, clause_id)` **真正通过一次验收**，或经**实质性契约/L1 修订**（非重复澄清）才清零。
4. **触发 CCR**：任一 `(scope_id, clause_id, fingerprint)` 达到 `substantive_fail_count >= 2` 或同条款连续两次产物树哈希不变（收敛硬闸）。

### 5.2 `exec-protocol/v2` 协议扩展（Stage B）

- `se_contracts/protocol.py::ROUTES_V2` 新增：`criteria_change_request`（L3→L2）、`ccr_decision`（L2→L3）；`CONTROL_ACTIONS` 新增 `ADOPT_CONTRACT_REVISION`。
- 提交 CCR 后对应范围进入 `AWAITING_CCR_DECISION` 阻塞态，严禁 L3 自批；契约升版后旧 `acceptance_basis_sha256` 报告自动作废。

---

## 六、核心设计四：零矛盾权限矩阵、双上限与 Shadow Mode（修复 R2-4 / R2-5）

### 6.1 显式权限矩阵（零例外、零笔误）

| 变更类型 | 适用条款 / 模块范围 | A0 & Stage A | Stage B（经 Shadow Mode 定量达标并签批开启后） | 消耗配额？ | 触发 G2 场景重批？ |
| :--- | :--- | :---: | :--- | :---: | :---: |
| **`HARD` 任何变更（改文案、改阈值、换测法/别名）** | **`HARD`** | **仅人工（G2/G3 或 L1 Delta RFC）** | **仅人工（0-Token 守卫零特例，严禁自动改 `HARD`）** | — | 是（若改场景） |
| **`CLARIFY`（同义澄清/补隐含边界，不降检查）** | `TARGET` / `ADVISORY` / 非 `HARD` 接缝 | 人工 / L2 QA | 可自动（**同一 `(scope, clause)` 免费限 1 次**，第 2 次起扣配额或转人工） | 首 1 次 0，后续 +1 | 仅改说明时否；改场景则是 |
| **`EQUIVALENT_MEASUREMENT`（命中人工审批的预注册确定性别名表）** | **`TARGET`**（不含 `HARD`） | 人工 | 仅限命中**人工审批且版本化**的 `check_registry` 等价别名表时可自动；表外一律人工 + 独立 QA 复核 | +1 | 改场景文件则**必须重走 G2** |
| **`IN_ENVELOPE_TARGET`（L1 显式 `target<=`/`target>=` + 已注册探针，在 `authorized_envelope` 内单步调整）** | **`TARGET`**（`auto_adjustable=true`，不含 `in_band`） | 人工 | 可自动（只改 `acceptance_contract/v1.active_threshold` 并重算 `acceptance_basis_sha256`，**不改 G2 场景字节**；须满足 `max_step_ratio` + 单范围 ≤ 2 + 项目总上限未满） | **+1** | 否（因场景只引 `threshold_ref`，字节不变；若改场景逻辑则是） |
| **`TRIM_ADVISORY`（裁剪建议项）** | **`ADVISORY`** | 人工 | 可自动（须双上限未满并写入保真摘要） | **+1** | 否 |
| **`INTEGRATION_CONFLICT_DESCOPING`（合验冲突降档 `Q3→Q2→Q1`）** | 非 core 且 `P1/P2` 协从模块 | **仅人工提案** | **仅人工审批**（第一版禁止自动） | 人工留痕 | 若减场景则是 |
| **降档至 `Q0` 存根占位** | **非 core 且 `P1/P2`**（对齐 `descoping.py:19, 240`） | **仅人工（硬规则）** | **仅人工（严格保留 `descoping.py:240-241` 硬锁，不可通过 config 放宽）** | 人工留痕 | 是 |
| **超 L1 `authorized_envelope`、删必做检查无替代、触碰 Canon/ADR/发布硬门** | 任意 | **禁止自动 → 人工豁免或 `change_request/v2` 回流 L1** | **禁止自动 → 人工豁免或 `change_request/v2` 回流 L1** | — | L1 升版后重走 G2 |

### 6.2 0-Token 包络守卫与双上限（Stage B）

`evaluate_ccr_envelope()` 7 条确定性硬检（全 True 才放行，否则转人工或回流 L1）：
1. `envelope_policy.enabled is True` 且 `shadow_mode is False`（Shadow Mode 下只记 `shadow_recommendation`，一律返回 `REQUIRES_HUMAN`）；
2. 条款强度与变更类型严格命中 §6.1 权限矩阵中的自动格（**`HARD`、冲突降档、`Q0`、`in_band` 零例外硬拦截**）；
3. `IN_ENVELOPE_TARGET`：`target_spec.auto_adjustable is True`（源自 L1 显式 `target<=`/`target>=`），新值落在 L1 原始 `authorized_envelope` 内且单步不超过 `max_step_ratio`；
4. `EQUIVALENT_MEASUREMENT`：仅限命中带版本摘要的人工审批等价别名表，覆盖不减；
5. `CLARIFY` 免配额仅当 `clause.clarify_free_used is False`（用完即置 `True`）；
6. **双上限**：`scope_or_clause_adjustment_count < 2` **且** `session.project_auto_adjustments_used < max_project_auto_adjustments`（默认 `4`）；
7. 不修改已冻结的 G2 场景字节、不触碰 `real-entry/v1` 与必需组清单。

所有自动批准固定落账 `approved_by: "auto_approver"`、`auto_approver: "L2_ENVELOPE_POLICY/v1"`（绝不冒充人工），进入 `QA_FINAL_REPORT` 验收保真摘要，支持人类随时一键撤回（`revoke`）。

---

## 七、核心设计五：带“能做到 / 做不到”清单的 L1 回流协议（`change_request/v2`）

### 7.1 `change_request/v2` Schema 与同步兼容改造

> **必须同步改两处 `extra="forbid"` 模型**：`se_contracts/schemas.py::ChangeRequest`（L344）与 `deliberation/schemas.py::DeltaRfcInput`（L606）同步追加以下可选字段（默认 `None` / `[]`），保证历史 `change_request/v1` 100% 兼容。

核心新增字段（完整样例见本节末尾）：
- `trigger_source` 新增 `"verification_escalation"`（兼容原有 4 个值）；
- `escalation_context`：`scope_kind`、`scope_id`、`contract_revision_reached`、`substantive_failure_records`（含三元组计数）、`l2_adjustments_exhausted`；
- `proven_capabilities[]`：**已验证能够做到**的 `req_id`、`group_id`、`verified_scope`（区分 `solo_only` / `solo_and_merged` / `seam_verified`）、`verified_ac_ids`、`summary`、`evidence_ref`；
- `unachievable_or_conflicting[]`：**反复做不到**的 `source_req_id`、`source_ac_id`、`strength`、`failure_stage`、`involved_tasks`、`failed_check_ids`、`attribution_confidence`、`evidence_summary`；
- `capability_boundary`：`what_works_reliably[]` + `what_fails_reliably[]`（明确退到哪一步能稳过）；
- `l2_adjustment_history[]`：L2 做过的调标记录与结果；
- `recommended_l1_options[]`：供人类导演/L1 策划选择的最小改稿选项（含 `keeps_proven_reqs` 与 `modifies_reqs`）。

**完整样例**：

```yaml
schema_version: "change_request/v2"
request_id: "CR-20261221-01"
project_id: "example-game"
base_spec_version: "v1.0.0"
trigger_source: "verification_escalation"
impacted_req_ids: ["SYS-002", "ART-002"]
problem_statement: "XINTEG-01 接缝回放连续两次在同一指纹失败，人工分诊确认属需求层冲突。"
requested_delta: "建议 SYS-002 连续按压改为 3 档离散窗口，并拆离 ART-002 同屏叠加层。"
escalation_context:
  scope_kind: "seam_integration"
  scope_id: "XINTEG-01"
  contract_revision_reached: 1
  substantive_failure_records:
    - { clause_id: "SEAM-XINTEG-01-01", fingerprint: "<sha256>", count: 2 }
  l2_adjustments_exhausted: false        # Stage A 无自动调标，恒为 false
proven_capabilities:
  - { req_id: "SYS-001", group_id: "TG-GDD-M01", verified_scope: "seam_verified",
      verified_ac_ids: ["SYS-001-AC1", "SYS-001-AC2"], summary: "核心状态机与胜负闭环已合流并通过接缝检查",
      evidence_ref: "receipt:seam-xinteg-00-r2" }
  - { req_id: "ART-002", group_id: "TG-GDD-M02", verified_scope: "solo_only",
      verified_ac_ids: ["ART-002-AC1"], summary: "单独验收通过，未经组合验证", evidence_ref: "receipt:rec-m02-01" }
unachievable_or_conflicting:
  - { source_req_id: "SYS-002", source_ac_id: "SYS-002-AC1", strength: "HARD", failure_stage: "seam_integration",
      involved_tasks: ["SYS-001", "SYS-002"], failed_check_ids: ["SEAM.REPLAY.CROSS_MODULE"],
      attribution_confidence: "MEDIUM", evidence_summary: "回放桩只支持离散帧动作，毫秒级连续按压在跨模块并发时无法稳定复现" }
capability_boundary:
  what_works_reliably: ["离散档位触发（2~3 档）在回放与真实入口均稳定"]
  what_fails_reliably: ["毫秒级连续时长判定与双模块同屏叠加同时启用"]
l2_adjustment_history: []
recommended_l1_options:
  - { option_id: "OPT-A", delta_tier_hint: "TIER_A_LOCAL_TUNING", title: "连续时长改为离散三档",
      keeps_proven_reqs: ["SYS-001"], modifies_reqs: ["SYS-002", "ART-002"] }
```

### 7.2 升版标脏与严格复用口径（修复 R2-5）

L1 消费 `change_request/v2` 走 `deliberation/delta_rfc.py` 产出新版 handoff + `$0` 确定性 `diff_summary.yaml` 后，L2 `orchestrator/delta_reconciler.py` 按以下严格规则对账：
- **依赖闭包全标脏**：将 `modified_ids`、`added_ids`、变更的共享契约/上栏/Canon/ADR，以及传递闭包内所有受影响的 **`XINTEG-*`、下游 `INTEG-*`、`QA-FINAL`** 一并标脏重跑并重编译 `acceptance_contract`；
- **严格复用条件**：仅对**依赖闭包之外**且在旧版本已达成 **`merged` 或 `seam_verified`** 状态的产物标 `REUSED` 并继承原提交哈希；**`solo_only` 证据绝不按已完整合流验证来复用**。

---

## 八、代码改造清单、在途迁移与 UI 可观测性

### 8.1 模块清单（精确映射到 A0a / A0b / A1~A2 / Stage B，修复 R4-5）

| 里程碑 | 文件路径（新增 / 修改） | 核心改造内容 |
| :---: | :--- | :--- |
| **A0a-0** | `se_contracts/acceptance_contract.py`（新，**最先冻结**） | 冻结 `SeamVerifyReceipt` / `check_records` / `SeamReceiptStatus` / 6 个错误码（§4.4）；冻结 L1 标签与 `target_spec` 解析器（先支持新旧两种写法；缺 `target` 或无探针标 `auto_adjustable=false`、`in_band` 禁自动）、`acceptance_contract/v1` 模型与 6 条 0-Token 不变量 |
| **A0a** | `deliberation/step3_tree_fill.py`（改，**晚于 L2 解析器合入**）+ 同步更新 `docs/12_20_l1_l2_l3_acceptance_contract.md`、`docs/layer1_to_orchestrator_contract.md`、`AGENTS.md`（R4-6 防文档双源） | 扩展 `ACCEPTANCE_INTENT_RULE` 提示词与 `normalize_acceptance_criteria()`，输出 `[TARGET range=MIN~MAX target<=V]` / `target>=V`；同步更新 `mock_adapter.py`、`tests/test_l1_acceptance_intent.py` 与三份规范文档 |
| **A0a** | `se_contracts/seam_runner.py`（新） | 先落地 2 个纯静态受信任执行器：`SEAM.CONTRACT.SYMBOL_CLOSURE`、`SEAM.BUILD_AND_ENTRY_STATIC`（多维 `runner_env_digest` 复用 `build_smoke` + 静态 `check_*_entry_contract`，绝不跑终局 `run_*_entry`）；内置 `seam_runner_code_digest()` |
| **A0a** | `orchestrator/acceptance_compiler.py`（新）、`se_contracts/context.py`、`se_contracts/release_plan.py`、`docs/execution_checks.v1.yaml`、`se_contracts/check_registry.py`（改） | 在 G1+架构计划（含回退）后编译最小两级契约并冻结 `acceptance-basis/v3`（含 `seam_checkpoints` 与 `trusted_seam_runner_digests`，硬检 `SEAM.BUILD_AND_ENTRY_STATIC.trigger_groups` 必含入口生产组）；单任务收到 `seam_constraints_readonly`；注册静态 `SEAM.*` 检查；旧 `v1/v2` 项目零改动 |
| **A0a** | `execution_plane/total_store.py`、`execution_plane/total_merger.py`、`execution_plane/service.py`、`orchestrator/engine.py`（改） | `TotalStore` 新增独立表 `total_seam_receipts`（含 `runner_env_digest` 幂等主键）；`TotalMerger` 按“先写 `promotion_pending` → Git 快进 → 单 SQLite 事务写 `MERGED` + 全量旧 head 置 `SUPERSEDED` + 新 head 建 `PENDING` → `reconcile()` 崩溃恢复”实现；`_completion_blockers()` 阻断 `seam_receipts_missing_or_failed`；接通现有 `reject_total(rejected_group_ids)` 恢复闭环与 `max_seam_rework_attempts=2`；`engine.py` 取消 `v3` `_activate_xintegr_locked` 空壳放行 |
| **A0b** | `se_contracts/scenario_policy.py` / `scenario_runner.py`、`se_contracts/seam_runner.py`、`execution_plane/total_merger.py`、`orchestrator/engine.py`、写域表（改） | 新增 `seam_scenario/v1`、`load_seam_scenarios()`、`SEAM.REPLAY.CROSS_MODULE`；登记 `game/tests/scenarios/seams/` 为 `scenario_managed` 并接入 G2 `approve_scenarios`；`FinalDelivery` 支持同机 `repo_path` + 跨机 `tree_archive_ref`（`ArtifactBlobStore`）；落地 L2 对 **`HARD` 回放接缝用本机 `seam_runner` 强制只读独立复跑**（不一致报 `ERR_L2_SEAM_RERUN_DISAGREEMENT`） |
| **A0b** | `se_contracts/schemas.py`、`deliberation/schemas.py`、`orchestrator/change_request.py`（改） | 同步扩展 `ChangeRequest` 与 `DeltaRfcInput` 兼容 `change_request/v2`（零 `extra="forbid"` 回归）；落地**人工触发**的 `change_request/v2` 导出（只读证据汇总） |
| **A1** | `deliberation/delta_rfc.py`、`orchestrator/delta_reconciler.py`（改） | L1 Delta RFC 读取 `proven_capabilities` / `capability_boundary`；`delta_reconciler` 按依赖闭包（含 XINTEG、INTEG、QA-FINAL）标脏并排除 `solo_only` 复用 |
| **A1~A2** | `se_contracts/seam_runner.py`、`se_contracts/scenario_runner.py`、`orchestrator/fault_localizer.py`（新/改） | 补齐 `SEAM.ASSET.INDEX_BINDING`；扩展 `ROLE_QA_INTEG` 锁外编写全部 `system_interaction_matrix` 接缝回放场景（只引 `threshold_ref`）并纳入 G2 审批；落地置信度分级 `FaultLocalizer`；首个数值探针评估；上线 L2 UI 接缝回执与分诊抽屉及 `v2→v3` diff 迁移工具 |
| **Stage B** | `se_contracts/schemas.py`（`VerifyFinding` 增 `failure_category`/`failing_symbol_or_path`）、`se_contracts/level2_qa.py`、`se_contracts/protocol.py`、`orchestrator/acceptance_governor.py`（新）、`orchestrator/descoping.py`、`orchestrator/server.py`、`frontend/`（改） | 结构化失败指纹与降级规则（R4-1）、CCR 协议、三元组计数、Shadow Mode 对账（`N≥50`）、0-Token 双上限包络守卫、人工冲突降档提案（保留 `q0_requires_human=True`）、UI CCR 审批/保真摘要/一键撤回 |

### 8.2 配置开关（`orchestrator_runtime.yaml`）

```yaml
acceptance_governance:
  # A0 / Stage A：仅对新建项目启用 v3；在途 v2 项目默认不变
  new_project_basis_version: "acceptance-basis/v3"
  executable_xinteg_enabled: true
  max_seam_rework_attempts: 2             # 同一接缝检查点连续返工上限，超限报 ERR_SEAM_REWORK_LIMIT_REACHED 转人工升级
  auto_reopen_high_confidence_only: false # A0/Stage A 默认关闭（全人工分诊）

  # Stage B：默认全部关闭，须先跑 shadow_mode 达到定量退出门禁并经负责人签批后才可开启
  ccr_enabled: false
  l3_substantive_failures_before_ccr: 2
  envelope_policy:
    enabled: false
    shadow_mode: true
    policy_id: "L2_ENVELOPE_POLICY/v1"
    max_auto_adjustments_per_scope: 2     # 单条款/范围硬上限
    max_project_auto_adjustments: 4       # 项目级总上限
    max_target_step_ratio: 0.5            # 单步最大松弛比例
    allow_free_clarify_once_per_clause: true
    allow_hard_auto_modification: false   # 硬锁 false，不可覆盖
    allow_auto_conflict_descoping: false  # 硬锁 false，不可覆盖
    q0_requires_human: true               # 与 descoping.py:240 硬规则一致，不可覆盖
```

### 8.3 在途项目迁移策略（含条款 Diff 校验，修复 R2-5）

1. **默认不迁移**：历史/在途 `v2` 项目（如当前 `one-click-door-godot`）按 `SessionState.basis_schema_version = "acceptance-basis/v2"` 原样跑完，零作废、零破坏。
2. **新项目启用时点**：新项目在 **G1 确认引擎 + 架构规划完成（含回退）后、首次派发/G2 前** 初始化 `acceptance-basis/v3`。
3. **显式主动升级 `v2 → v3`**：
   - `PAUSE` 排空在途任务并保留历史 `v2` 回执快照；
   - 运行确定性 **`v2_vs_v3` 条款 Diff**：仅当任务条款语义等价且 `active_threshold` **未变严**时，才允许继承旧单组通过证据；**任何收紧的条款或新增 `seam_clauses` 必须标脏重验**；
   - 人类在 G2 重新审批冻结场景（含接缝场景）与 `acceptance-basis/v3` 后再 `RESUME`。

### 8.4 L2 控制面可观测性与撤回

- **A1~A2（Stage A 界面）**：`GET /api/projects/<id>/acceptance-contract`、`GET /api/projects/<id>/seam-receipts`，架构画布 `XINTEG-*` 节点展示真实状态（`PENDING`/`PASSED`/`FAILED`/`SUPERSEDED`）、`head_tree_sha256`、`seam_runner_code_digest` 与逐条 `SEAM.*` 记录；故障归因抽屉展示置信度标签、`suspect_tasks`、`seam_pair` 与一键导出 `change_request/v2`。
- **Stage B 界面**：`GET /api/projects/<id>/ccrs`、`POST /api/projects/<id>/ccrs/<ccr_id>/decision`、`POST /api/projects/<id>/acceptance-contract/changes/<change_id>/revoke`；并排展示 Shadow Mode 建议与人工裁决对账统计；G4 封版面板展示完整**验收保真摘要**与自动配额使用比。

---

## 九、分阶段实施路线与定量门禁（A0a → A0b → A1~A2 → Stage B）

### 里程碑 A0a：纯静态接缝闸门 + 独立回执台账（当前第一刀，可独立交付验证，零新场景格式依赖）

> **验证载体（R3-9 + R4-5）**：在途 Godot 链（v2）保持不变；A0a 用**固定冻结 handoff 夹具**（不依赖新场景格式或真 API）即可独立证明“静态接缝闸门 + 独立台账 + L3/L2 双阻断”真实生效。

| 任务 | 交付物 | 必过验证（单测 + 负例） |
| :--- | :--- | :--- |
| **A0a-0：冻结接口契约（先做）** | `se_contracts/acceptance_contract.py` 冻结 §4.4 全部 DTO（`SeamVerifyReceipt`、`check_records`、`SeamReceiptStatus`、6 个错误码）与状态迁移守卫 | 1）所有合法/非法 `SeamReceiptStatus` 状态迁移单测；2）`runner_env_digest` 确定性计算与变更失效单测。 |
| **A0a-1：L1→L2 `target_spec` 传递与文档同步** | `se_contracts/acceptance_contract.py` 解析与不变量，随后 `deliberation/step3_tree_fill.py` 标签扩展；同步更新 `12_20_l1_l2_l3_acceptance_contract.md`、`layer1_to_orchestrator_contract.md`、`AGENTS.md` | 1）解析 `[TARGET range=0.5s~1.0s target<=0.5s]` 与 `[TARGET range=45fps~60fps target>=55fps]`；2）**兼容性负例**：新格式喂给旧 `normalize_acceptance_criteria()` 仍保留为 `TARGET`、不被兜底成 `HARD`；3）无 `target`、无数值探针、`in_band` 均标 `auto_adjustable=false`；4）不破坏现有 L1 回归。 |
| **A0a-2：最小两级契约 + `basis/v3`** | `orchestrator/acceptance_compiler.py` + `context.py` / `release_plan.py` 改造 + 注册静态 `SEAM.*` | 1）G1+架构计划（含确定性回退）后成功编译 `v3` 并含 `seam_checkpoints` 与 `trusted_seam_runner_digests`；2）**入口触发组校验（R5-4）**：`SEAM.BUILD_AND_ENTRY_STATIC` 未包含入口生产组时被编译器拒绝，早期业务组合流不误触发；3）单任务收到 `seam_constraints_readonly`；4）在途 `v2` 项目 100% 零影响。 |
| **A0a-3：静态接缝 + 台账 + 崩溃恢复 + `reject_total` 恢复闭环** | `se_contracts/seam_runner.py`（`SYMBOL_CLOSURE` + `BUILD_AND_ENTRY_STATIC`）+ `TotalStore` `total_seam_receipts` + `TotalMerger` 两阶段提交/全量旧 head 失效/`reconcile()` 恢复/完成门 + 接通 `reject_total` + `engine.py` 取消空壳放行 | 1）无 `PASS` 台账行时，L3 `declare_complete` / `run_qa_final` 被 `ERR_SEAM_RECEIPTS_MISSING_OR_FAILED` 拒绝，L2 `XINTEG` 保持 `PENDING`；<br>2）**完整恢复闭环（R5-1）**：接缝 `FAILED` → `declare_complete` 被阻断 → 调 `reject_total(rejected_group_ids=[...])` → 责任组新包合入 → 全量旧 head 回执 `SUPERSEDED` → 新 head 接缝 `PASS` → `declare_complete` 放行；连续 2 轮仍失败触发 `ERR_SEAM_REWORK_LIMIT_REACHED`；<br>3）**静态 vs 终局门对照**：入口契约齐全但未通关的候选树，`BUILD_AND_ENTRY_STATIC` 必 PASS、终局门 `run_html_entry` 必 REJECT；<br>4）**两阶段崩溃恢复（R5-2）**：分别模拟“Git 快进后、SQLite 写 `MERGED` 前崩溃”与“写 `PENDING` 后、`seam_runner` 完成前崩溃”，重启后 `reconcile()` + `run_pending_seams()` 准确补齐，同主键已 `PASS` 幂等不重跑；<br>5）变更 runner/构建配置/harness/工具链版本导致 `runner_env_digest` 变化时，旧 `PASS` 失效不复用；<br>6）摘要越界、漏条、`MOCK` 回执均被 L2 拒收，原包 `MERGED` 状态不受污染。 |

### 里程碑 A0b：单条真实交互接缝 + L2 独立复跑 + 人工 `change_request/v2`（A0a 门禁全绿后启动）

> **验证载体**：新建 **HTML 小切片试点项目**（至少 2 个 SYS 需求 + 1 条 `system_interaction_matrix` 交互），单测/确定性桩证据与真实 API 证据分开汇报。

| 任务 | 交付物 | 必过验证（单测 + 负例） |
| :--- | :--- | :--- |
| **A0b-1：真实 `seam_scenario/v1` 交互接缝 + L2 强制独立复跑** | `seam_scenario/v1` + `load_seam_scenarios()` + `seams/` 登记 `scenario_managed` + G2 `approve_scenarios` 冻结 + `SEAM.REPLAY.CROSS_MODULE` + `FinalDelivery` 树快照（同机/跨机 `tree_archive_ref`）+ L2 用本机 `seam_runner` 强制独立复跑 `HARD` 接缝 | 1）`seam_scenario/v1` 不被单 `req_id` 过滤器误伤，且 `seams/` 目录不触发未归因阻断；2）缺已批准接缝场景文件直接阻断 G2；3）1 条真实交互接缝在 HTML 小切片端到端跑通（同时验证同机检出与 `ArtifactBlobStore` 跨机解包两条取树路径）；4）**对抗单测（R5-5）**：构造“L3 `SeamVerifyReceipt` 宣称 `PASS`，但 L2 本机独立复跑得到 `FAIL`”，断言 L2 拒绝投影 `RELEASED` 并报 `ERR_L2_SEAM_RERUN_DISAGREEMENT`。 |
| **A0b-2：人工触发 `change_request/v2`** | 同步扩展 `se_contracts/schemas.py` & `deliberation/schemas.py`、`change_request.py`（`delta_rfc` / `delta_reconciler` 改造留 A1） | 1）`DeltaRfcInput` 与 `ChangeRequest` 同时加载 `v1` 与 `v2` 零 `extra="forbid"` 错误；2）人工导出 `change_request/v2` 自动带出 `proven_capabilities`（区分 `solo_only` 与 `merged/seam_verified`）与 `unachievable_or_conflicting`；3）旧 L1 Delta RFC 读 v2 行为与 v1 一致。 |

### 里程碑 A1~A2：Stage A 扩面（A0b 跑通并经门禁后启动）

- **A1**：补齐 `SEAM.ASSET.INDEX_BINDING`；扩展 L2 `ROLE_QA_INTEG` 自动编写全部 `system_interaction_matrix` 跨模块接缝回放场景（只引 `threshold_ref`，不写死可变阈值）并统一走 G2 `approve_scenarios` 审批冻结；`delta_rfc` 读取能力基线、`delta_reconciler` 按依赖闭包标脏并排除 `solo_only`；评估首个数值探针（帧率或音频压低延迟）。
- **A2**：落地 `orchestrator/fault_localizer.py` 置信度分级与 UI 面板（架构画布 `XINTEG` 真实状态抽屉、分诊抽屉）；落地带条款 Diff 的 `v2→v3` 显式迁移工具。

### 里程碑 Stage B：CCR、Shadow Mode 与定量闸门开启自动包络（真跑实证后启动）

- **B1**：扩展 `VerifyFinding`（`failure_category` + `failing_symbol_or_path`）与 L2 QA 归一化器，必过 **4 组负例单测**：分别缺失 `failure_category`、`failing_symbol_or_path`、`defect_type`（或自由文本 `defect_type`）均不进入自动 CCR 计数，以及“同条款两次不同 `failure_category` 失败不触发 CCR”；落地 `exec-protocol/v2` CCR 协议 + 三元组精确计数 + `AWAITING_CCR_DECISION` 阻塞锁 + 升版作废旧报告。
- **B2（Shadow Mode 影子模式）**：部署 `orchestrator/acceptance_governor.py`（`shadow_mode: true`），只记录 `shadow_recommendation` 与人工实际裁决对账，不自动放行；同步上线人工冲突降档提案（保留 `q0_requires_human=True`）与 UI 一键撤回（`revoke`）。
- **B3（开启自动包络的定量退出门禁，修复 R2-5 + R4-6）**：必须**同时满足**以下 5 条并留档审计报告，方可由负责人书面签批对指定项目设置 `envelope_policy.enabled: true, shadow_mode: false`：
  1. 累计真实运行 CCR 样本 **`N >= 50`**（跨至少 2 次独立运行/项目；若早期试运行采用 `N >= 20`，文档与审批单必须显式标注为“试运行经验门槛、非统计保证”）；
  2. Shadow 建议与人工实际裁决一致率 **`>= 90%`**（**分母 = 全部 Shadow CCR 决策数**）；
  3. **误放宽率 `== 0%`**（**分母 = 所有 Shadow 建议 `AUTO_ADJUST`/放宽的决策数**；零例“Shadow 建议自动放宽，但人工判定有害或越界否决”）；
  4. 影子期间零未解决的治理回归/自证绕过事故；
  5. 负责人书面签批记录（`approved_by`、`approved_at`、`audit_report_ref`）写入项目配置审计日志。

*(每一阶段合入前均须跑通 `python tools/test_gate.py full --jobs 8`、前端断言测试，并同步更新 `AGENTS.md` §2.1 & §3 及关联规范文档。)*

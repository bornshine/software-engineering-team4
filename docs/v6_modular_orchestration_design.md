# 编排层 v6 模块化架构调整设计报告

> 版本：2026-12-18（v6 + **v6.1 追补** §14 + **v6.2 可视化二轮重构** §15 + **v6.3 五雷点纯编排层追补** §16） · 分支：`new-SE`（未合并 `main` 或其他分支）
> 范围：v6/v6.1/v6.2 为 `orchestrator/` + `frontend/` + `orchestrator_runtime.yaml` + `tests/`（未修改 `execution_plane/`、`se_contracts/`）；**v6.3 相对合入基线 `b53b9dd` 只叠加 4 个 `orchestrator/*.py`、1 个测试与本文档（详见 §16）**；`b53b9dd` 自带的执行层/契约层改动原样保留
> 依据：用户需求、《orchestrator_v6_redesign_report.md》原方案、独立评审（失实/冲突/技术缺陷/遗漏）、现有代码与测试
> 配套阅读：`docs/orchestrator_guide.md`、`docs/execution_remote_pilot.md`、`docs/test_gate.md`

---

## 0. 结论摘要（先看这一页）

1. **原 AI 方案不能直接照做。** 它的问题诊断有价值、R1~R6 风险清单和双轨边思想值得保留；但存在失实（把 L3 已有的单任务自检说成 L2 独有）、越界（要改 `execution_plane/` 与共享 `se_contracts/`，与"只改编排层和可视化"冲突）、内部矛盾（分级授权、配额、Q0 语义），并且**没有完成用户对问题二的要求**：全文 0 Token 的确定性 XINTEG 推导、没有 LLM 建图、没有模块内小任务；问题二仍只问"高耦合簇合并 2~4 个还是每对模块一个节点"这个用户已经否定的粒度。详见 §2。
2. **本次已实现 v6 的编排层与可视化部分：**
   - **LLM 画模块化 DAG**：`arch-plan/v1`，LLM 输出语义结构（模块、模块内微步骤、跨模块契约/仲裁/联调关系、硬依赖），确定性校验器校验引用/覆盖/无环/写域，最多 2 轮修复，仍失败回退确定性基线并留审计；可配置 `off / deterministic / api / mock`。
   - **模块化排期与联调**：`compile_architecture` 生成 `E1 plan v3`（模块组、组级依赖、联调节点 `XINTEG`、每任务微步骤 `substeps` 与验收重点）；E1 顶层新增 `architecture_directive`、`quality_directives`、`delivery_directive`、`capabilities`；**不改** `execution_plane/` 与 `se_contracts/`，旧 L3 仍按原协议工作。
   - **动态减重（分级授权）**：`descoping/v1`；执行层/导演提交时间压力报告 → 只对**未开工**生产任务逐档降质（Q3→Q2→Q1→Q0），迭代重算 CPM、按真实关键路径收益挑选；P2 自动、P1 与任何 Q0 必须人工审批、P0/TECH/INTEG/QA-FINAL/XINTEG 永不减、核心模块保底 Q2；配额与步数上限；不能填平时返回 `awaiting_approval` / `cannot_meet`，不谎报达标。
   - **职责委托契约（为"检验/合流/入库交给执行层"立接口）**：E1 携带 `delivery-directive/v1`（执行层自检、合流到目标分支、提交、回执要求）；L2 能审计 `merge-audit-receipt/v1`（证据摘要 + Git 真值）；合法回执到达时 L2 跳过 E8 重建/合并，只复核 Git；本期 `l2_keeps_e8_gate: true` 保留旧 E8 兜底。
   - **可视化架构视图**：默认"架构视图"，展示模块卡片（模块进度、完成/进行中/待开始、减重徽标）、模块内子任务与微步骤、跨模块契约/仲裁/依赖边（带满足/待满足/阻塞状态）、XINTEG 联调节点、待审批提案；v6.2 起移除旧三层树"模块脉络"，改为"架构视图（带波次带/W-# 顺序/跨模块边）+ 四阶段泳道（模块 × 阶段 × 小任务 + D/A/C 关联矩阵 + 前置/下游 chips）"两种视图，旧后端/关闭规划的数据仍自动回退旧拓扑。
3. **测试结果（v6.2 基线；v6.3 见 §16.4）**：v6.2 全量 `python -m unittest discover -s tests -p "test_*.py" -v` 跑 **482 项 → `OK (skipped=6)`**（476 passed / 0 failed；日志 `.team/full_test_v62.log`，831.823s），详见 §15.6。此前 v6.1 全量 471 项 → `OK (skipped=6)`（553.435s）；v6 首轮 427 项仅 `test_l1_robustness` 时序敏感用例因高负载偶发失败（单跑通过，未改该路径）；v6.1 首轮 471 项仅 `test_v6_architecture` 一条旧 legacy 断言（`assertFalse(arch["enabled"])`）与只读回填语义冲突，已改为显式断言"展示回填但执行不变"，复跑全绿。前端 `tests/test_arch_viz_frontend.mjs` **641 checks 通过**（v6.1 为 592）；真实 HTTP + Headless Chrome 现场检查 **25/25 通过**（v6.1 为 21/21）。**v6.3（纯编排层五雷点追补，合入 `b53b9dd` 后）**：新增 `tests/test_v63_selective_rework.py` 11 项全过、上游委托/E8 契约回归 4+12 项全过；相关子集 118 项中仅 6 个 Windows teardown `WinError 32`、无断言失败；最终合并树全量套件已运行一部分、按用户 2026-12-18 00:57 指示（"测试明天弄、先上传"）提前停止，最终汇总待明日补跑（见 §16.4 的如实记录）。
4. **真实 LLM 调用结果（如实告知）**：v6 首轮实测时本地 magpie 网关 502/超时，已改"传输类失败立即回退"（§4.7）。v6.1 复测网关已恢复可达：`auto/glm-5.4` 极小请求 5.7s OK、模型中心显示"运行中"，但用真实 handoff（`handoff/proj-546523/v1.0.0`、39 条基线任务）完整建图仍 **180s 超时**（`auto/glm-5.4` 与 `auto/deepseek-v4.1-flash` 均失败，`attempts=1`、`usage.calls=0`），按设计**自动回退确定性基线**（`source=deterministic_fallback`：15 模块 / 31 任务 / 80 条跨模块链接 / 15 条仲裁 / 48 个 XINTEG / 每任务 4 条微步骤）。探针定位：prompt 约 24.4k tokens，输出 ≤1024 tokens 时 6.2s 正常，≥2048 tokens 即 80–180s 超时——完整架构 JSON 远超网关当前可承受输出长度。**结论：真实 LLM 产出 DAG 尚未在本环境端到端成功，当前新项目实际使用确定性回退图、旧项目使用只读回填图；LLM 路径（采纳、修复、软质量拒绝、回退）由注入式 fake client 单测覆盖。** 后续需分阶段生成（骨架→分模块细节→关联）或修复网关；详见 §11.3、§14.6 V4、§14.7。
5. **必须如实说明的边界**：
   - 本期**没有**修改执行层。把"检验/合流/入库"真正交给 L3，需要 L3 实现新的 E1 顶层字段与 `merge_audit_receipt`；当前已经把"给执行层下什么"定义成可交付契约，并保留了 L2 独立验收兜底。
   - `XINTEG` 是**L2 侧的联调检查点**，不是自动执行集成测试的 runner；它按触发任务状态自动置位，真实联调验证仍需执行层/CI 做（见 §5.4 与 §10）。
   - 减重效果以 CPM 估算与执行层上报为依据，存在估算偏差与自报风险；授权、配额、保护是"控制风险"而不是"证明真实省时"。
   - 可视化已渲染减重提案列表与徽标、待审批计数，但**审批按钮未接入前端**（后端 `/descoping/decide` 已可用）。
6. **v6.1 追补（回应"第二层可视化/DAG/模型分配"三问，见 §14）**：第一版 v6 只在新项目初始化时生成真实架构，且只有 `architecture_plan.json` 存在时前端才渲染架构视图；因此**已有旧项目**（如 `proj-546523`，39 个任务在跑）打开后仍回退旧拓扑，看起来"第二层没改、没有 DAG 图"，且模型中心只有一个 L2 槽（独立 QA），看不到"画 DAG 的 agent"。v6.1 修复：① 旧项目按既有任务 `gdd_ref` 归属 + GDD 交互矩阵生成**只读展示用**模块化 DAG（`source=legacy_backfill`，8 模块 / 39 任务 / 27 条跨模块边，界面明确标注"只读诊断视图"，不参与 E1/派单/减重）；② `/topology` 增加 `planning` 状态、`POST /architecture/plan` 幂等补齐，前端自动触发/轮询/重试/横幅；③ 新增 `orch::ROLE_DAG_ARCHITECT` 并接入模型中心与 `ArchitectModelRegistry`（可单独选模型/热切换）；④ Studio 内嵌布局改为"画布在上、详情在下"并修复自动适配时机（Studio 85%、独立页 67%，不再被裁切）。真实 HTTP + Headless Chrome 现场验证 21/21 通过（§14.7）。
7. **v6.2 追补（回应"看不到每个模块的小任务与模块间联系、不想再要三层树"，见 §15）**：后端 `topology.py` 增加只读 `ordering`（硬依赖波次 + 稳定全序 + 模块内任务 `#n` 批次，含环保护，不写 plan、不影响调度）；前端默认 `架构视图` 增加波次带与 `W#·#全序` 标记、模块卡片内直接列任务，并新增 `四阶段泳道`（每行一个模块 × 四个阶段，交叉格为任务小卡；顶部可折叠 D/A/C 关联矩阵；行头显示前置/下游；右侧/下方详情可点任务/矩阵格/联调节点）；移除旧三层"模块脉络"按钮与文案。Studio 内嵌改为上下布局、四阶段完整可见、关联矩阵默认折叠；修正波次标题重叠与字号/裁切。真实 Chrome：25/25 检查通过；后端 `test_arch_ordering` 等 115 项定向测试通过；截图见 `docs/assets/v6.2/`。

---

## 1. 背景与用户要求

### 1.1 用户原始诉求

- 编排器后续主要**为执行层分派任务**；执行层时间不够会向编排器报告；收到报告后由人（或按分级授权策略）对**还没开工的任务减重**——降低不太重要任务的质量，把时间空出来完成游戏核心部分。
- 把**检验、代码合流、代码入库**尽量交给执行层完成。
- 可视化要能看清：**当前做了哪些任务、完成了哪些模块、哪些模块之间有关联**；不要现在的"策划方案→模块→小任务"三层分法；希望**分细一点**：多个模块、每个模块有自己的小任务、不同模块之间有联系，便于后续**模块联调检测**。
- 输出一份**详细设计报告**：说明改动方案、这样做的后果、针对后果的解决方案，以及**修改后给执行层的到底是什么**。
- 持续跟进直到跑完所有要求、测试通过后，上传到 `new-SE` 分支；**不合并 main 或其他分支**。

### 1.2 三个问题的最终拍板

| 编号 | 用户回答 | 本方案如何落实 |
|---|---|---|
| 问题一 | **采用分级授权** | §6：AUTO / HUMAN_APPROVAL / FORBIDDEN 授权矩阵 + 配额 + 逐档降级 + 审批 API/事件/界面 |
| 问题二 | 不满意原回答。接到策划文件就应据其画 DAG：**先按模块拆分，每模块有自己的小任务，模块之间有相互关联**；不能拆成几个平行模块各跟一堆小任务、模块间没联系；脚本建图太单一、没层次没联动；**改为更聪明且严谨的大模型来画** | §4 用 LLM 做语义建图（`arch-plan/v1`），§5 用确定性编译器把模块/子任务/关联编译为可执行排期与联调检查点；LLM 不被盲信：校验 + 修复 + 回退 |
| 问题三 | **只改编排层和可视化** | 只改 `orchestrator/`、`frontend/`、配置与测试；**未改** `execution_plane/`、`se_contracts/`。跨层职责以 E1 顶层"增量可选字段 + 委托契约"表达，旧执行层忽略未知顶层字段仍可运行 |

> 术语提醒：本文中 **问题一/二/三** 指用户提出的三个决策问题；**Q3/Q2/Q1/Q0** 指任务质量档位（Q3 为完整交付，Q0 为延后/最小占位），两者无关。

### 1.3 范围与"全部交给执行层"的结构性冲突（必须先说清）

用户要求"A 检验/合流/入库全部交执行层"与"B 只改编排层和可视化"存在结构性冲突：当前检验、E8 合流、main 入库都在 `orchestrator/e8_receiver.py` / `engine.py`，执行层没有持久工作区/Git（`execution_plane/service.py:2328-2329` 每次用一次性 `TemporaryDirectory`）。**只改 L2 不可能让 L3 凭空获得合流入库能力。**

本方案的取舍：

1. **本期只做编排层与可视化，不碰执行层与共享契约库**（满足 B）。
2. 在编排层内把"给执行层的交付契约"做出来并下发：`delivery_directive` 明确自检、合流、提交、回执要求；L2 已实现回执审计与跳过 E8 的逻辑。只要执行层后续按契约返回合法 `merge_audit_receipt` + `verification_evidence`，L2 即可不再重复构建/合并。
3. 过渡期默认 `delegation.mode: delegated` + `l2_keeps_e8_gate: true`：**没有回执时 L2 仍走旧 E8 闸门**；只有合法回执才跳过；非法回执直接 `TECH_REJECTED`；把 `l2_keeps_e8_gate` 设为 `false` 才会强制"无回执即拒绝"。
4. 执行层真正接管检验/合流/入库列入下一阶段变更（需改 `execution_plane/` + 其仓库模型，见 §12），不在本次提交内。

---

## 2. 对原 AI 方案（`orchestrator_v6_redesign_report.md`）的评审

> 评审基于当前代码（main @ `3fc28ae` 工作树）逐行核对；完整版见 `.team/report_review.md`（工作区内部产物，不随仓库提交）。

### 2.1 总体判断

| 维度 | 结论 |
|---|---|
| 问题诊断 | **合理**：生产任务只硬依赖 `TECH-001`、模块内无微结构、跨模块关系只是软提示，三点与代码一致 |
| 风险意识 | **有价值**：R1~R6 识别了"运动员兼裁判、契约断链、虚报时间、双端分裂、环、漏联调"真实风险 |
| 可实施性 | **不足**：多处把"已有能力"当"新增"、把"待做"写成"已定"；关键机制（LLM 建图、双端版本、E1 组传播、回执信任、L3 Git 模型）没有设计 |
| 与用户要求一致性 | **不合格**：问题二被换成"XINTEG 粒度二选一"，仍然是 0 Token 确定性方案；范围越界修改 L3；Q1 授权矩阵自相矛盾 |
| 能否直接采用 | **不能**。本方案保留其风险清单、质量档位、双轨边、回执/版本单一事实源等方向，按 §2.3/§2.4 的修正后重写实现 |

### 2.2 失实 / 过时事实（F1~F7）

| 编号 | 原方案说法 | 核对结果 |
|---|---|---|
| F1【高】 | "L2 不再运行 L1/L2 QA 与 build/smoke"，检验是 L2 独有 | **失实**。L3 已做单任务自检：`execution_plane/service.py:22,84,2534-2551` 调 `se_contracts.level1.run_level1_checks`（含真实 `SCENARIO.REPLAY`、`AI.REVIEW`、`SYS.LANDING.REF.v1`、`FILE.MANIFEST.v1`）。而 L2 的 build/smoke 不只在 E8：`e8_receiver.py:523`、`engine.py:555-568`（G1/基线冒烟）、`engine.py:2014-2030`（QA-FINAL）。正确定位是"**L3 已做单任务自检，L2 做集成级独立复检**" |
| F2【高】 | "十几 MB 源码/图片不用回传 L2"是 v6 新收益 | **过时**。现状已是内容寻址 blob + 阈值外置（`protocol.py:55` `INLINE_ARTIFACT_THRESHOLD_BYTES=256KB`、`storage_ref`，`engine.py:1577,1739` 解码）。真正收益是省去 L2 的物化/校验/构建的 CPU 与等待 |
| F3【中】 | "L2 校验签名回执"是现成防线 | 仓库只有事件信封对称 HMAC（`protocol.py:252,339-349`，默认本地免签），无非对称密钥/证据签名/轮换设计；HMAC 只证明消息来自持共享密钥的 L3 进程，不能证明测试真实跑过 |
| F4【中】 | 状态用 `PENDING/QUEUED → EXECUTING → VERIFYING → MERGING → COMMITTED` 一套 | L2 `TaskStatus` **没有** `QUEUED`（`schemas.py:399-408`）；L3 item 有 `QUEUED/EXECUTING/SUBMITTED/SCREENING/APPROVED/...`。混成一套会导致前端出现无数据源状态；减重判定必须以 L3 item state 为准 |
| F5【中】 | 减重只需"更新 `effective_estimate_hours`"或加 `weight_factor` | `cpm.py:28-29 _effective_duration(t)` 实际读 `estimate_hours + delay_hours`；不改 `compute_cpm` 或写回字段则 CPM 不变。原报告未提 `progress_cp` 分母、`SKIPPED`、`KIND_TO_PILLAR`、`dispatch_priority_key` |
| F6【低】 | 三份契约"不可篡改" | 契约会随 `spec_version`/Delta 被重写（`workspace_manager.py:275`、`delta_reconciler.py:336-337`、`contracts_builder.py:107-218` 支持 `previous_contract`）。应为"同一 spec_version 内可校验哈希、不可变；升版走 Delta 留 diff" |
| F7【低】 | 新节点 `MOD-INTEG-<module>`、`RELEASE-QA` | 与现有 `INTEG-<gdd_id>`（`dag_builder.py:159-178`）、`QA-FINAL` 重名/重复；是替换还是并存未说明，影响旧数据/测试/前端。报告标"新增"的 `descoping_engine.py`、`build_cross_module_clusters` 等确实不存在，属提案不属失实 |

### 2.3 与用户要求 / 回答的冲突（C1~C5）

| 编号 | 冲突 | 说明与修正 |
|---|---|---|
| C1【高·核心】 | **问题二被直接违背** | 原报告 §2.3 标题即"XINTEG 自动推导算法（0 Token）"，§7 问题 2 只让用户选"高耦合簇合并 2~4 个"或"每对模块一个节点"——问的是用户已否定的粒度，全文无 LLM 客户端/提示/校验/回退/预算/审计设计。修正：LLM 负责语义结构，确定性校验器负责合法性，见 §4 |
| C2【高】 | **模块互联仍只是可视化软约定** | `contract_link/arbitration_link` 不进 Kahn/CPM，`XINTEG` 硬前置是等待模块全部完工的 `MOD-INTEG` →"立即联调"实际是串行集成。修正：LLM 判断必要的跨模块硬依赖（校验环、克制使用）；XINTEG 触发下沉到**任务级**并成为全局联调检查点；契约/仲裁边进入"联调视图 + E1 指令 + CPM 提示"，同时不直接进排期以免死锁与整组串行，见 §5 |
| C3【高】 | **问题三越界** | 原报告要改 `execution_plane/service.py`、`se_contracts/schemas.py+protocol.py`、`engine/e8_receiver` 并阶段三迁移；与"只改编排层和可视化"冲突。本方案严格限定 L2+前端，跨层通过 E1 可选字段与委托契约表达，见 §1.3、§7 |
| C4【中】 | **分级授权内部不自洽** | 原报告一边说 P2 自动、一边说"导演确认后一键下发"；P2→Q0 是否自动、P0 装饰归 AUTO 还是 HUMAN、"35% 配额"的分母/口径/触顶行为、核心保护与 P0 装饰的冲突均未定义。修正：显式二维授权矩阵 + 配额 + 硬保护，见 §6.3 |
| C5【中】 | **"只减未开工"口径未落到 L3** | L2 的 PENDING 不代表 L3 未开工。修正：减重判定读 L2 `PENDING/READY` **且** L3 `item_states[tid] == "QUEUED"`（未上报的按 QUEUED，缺 `item_states` 仅按 L2）；不在 QUEUED 的拒绝；执行层必须上报任务级 `item_states`，见 §6.1、§7.4 |

### 2.4 技术缺陷与遗漏（T1~T12 / O1~O15 摘要）

| 编号 | 问题 | 本方案的回应 |
|---|---|---|
| T1【高】 | LLM 幻觉/漏任务/环/绑定既有 req_id/非确定性/成本全部未设计 | 只允许在既有生产任务上做**重排、微步骤、关联、模块归属**；ID 不可增删改；引用全部对 bundle 校验；硬依赖无环 + 模块图无环；修复 2 轮；失败回退；记录 model/prompt 版本/plan_hash/meta；token/超时上限。§4 |
| T2【高】 | 已有两个 `revision_seq`（L2 plan 恒 1；L3 自行 +1），原报告当成新字段且方向相反 | 本期**不新造版本协议**：沿用现有 `revision_seq` 逻辑，不宣称"L2 为唯一递增事实源"；版本统一与 CAS 留给执行层联调阶段（§12） |
| T3【高】 | E1 组级传播会把跨模块硬依赖抬成"整组串行"；原报告拆 `TECH-001`/新 TaskKind 无法被 L3 接纳 | 不拆 `TECH-001`；`XINTEG` 为 L2-only `TaskKind.INTEG`（`is_l2_only`），**不派发 L3**；生产任务保持原 kind/req_id；跨模块硬依赖只由 LLM 克制给出，默认用软联动，见 §5.2/§5.3 |
| T4【高】 | `contract_link/arbitration` 不参与排期→联调可能漏触发 | XINTEG 覆盖每一个跨模块交互对/契约边；触发任务级；`_activate_xintegr_locked` 在触发任务全部 SUCCEEDED 时置位并阻断依赖它的 QA-FINAL，见 §5.2/§5.4 |
| T5【高】 | "只验签名回执"防不了橡皮图章 | 本期不宣称零信任/防伪造：回执校验 = 绑定（group/spec/commit/tree）+ 证据摘要一致性 + 全部 PASS + Git 真值（commit 存在、tree 匹配、integration_base 是祖先、可从目标分支到达）；并**默认保留 L2 E8 独立验收**。真正的独立验证/签名密钥/CI 是后续工作，见 §10 R6 |
| T6【高】 | 减重与 CPM 耦合、关键路径漂移、贪婪不收敛 | 每应用一档就重算 CPM 与缺口，候选收益按 `cp_before - cp_after` 排序；逐档降、受 `max_steps_per_task`/步数/配额约束；pending 提案计入模拟；终止于 `within_budget / awaiting_approval / cannot_meet`。§6.4 |
| T7【高】 | `Q0_DEFERRED` 与"绝不删契约/空实现/SKIPPED"语义矛盾 | **不引入 Q0_DEFERRED 状态、不删任务、不把 Q0 映射为 SKIPPED**；Q0 只是质量档位（factor 0.25，保留契约占位/最小可见实现，验收仍要求核心接口与场景加载安全）；是否真的延后由后续 E8/QA 决定。§6.2 |
| T8【高】 | L3 无持久工作区/Git，合流入库下放是运行模型重构 | 本期不动 L3；只定义契约；把"执行层需要拿仓库/锁/基线/提交/回滚"列为下一阶段设计评审，见 §12 |
| T9【中】 | 阶段路线把最关键的两件事排最后或不做 | 本次先交付"LLM DAG + 模块化联调 + 减重 + 可视化 + 委托契约"竖切片；执行层接管作为下一阶段 |
| T10【中】 | 前端重构遗漏现有能力、API/状态契约、UI 真话 | 新视图作为**追加字段/追加视图**：旧 topology 字段不变，`architecture` 为 None 时回退旧视图；不虚构状态；旧测试保留，新增架构视图测试。§8 |
| T11【中】 | 35% 配额与填平缺口冲突无兜底 | 配额触顶或候选耗尽时返回 `awaiting_approval`（有人工候选）或 `cannot_meet`（无候选），附 `residual_gap_hours` 与原因，建议 `request_descoping` 返回人工升级；不自动放宽配额 |
| T12【低】 | 执行层自报时间不够仍是自证 | 本期承认并限制：只在报告包含数值型 `available_hours`/`estimated_remaining_hours` 时触发；减重只降质不删任务、受硬保护；建议后续用 Git 提交时间、任务 claim/执行历史做交叉校验（§10 R5） |

**原报告完全遗漏或一笔带过的项（O1~O15）**：L2 LLM 接入与配置/密钥/预算（O1）、LLM 输出校验修复回退（O2）、E12 遥测只有 `capacity/paused/active_freezes` 并无任务级进度/velocity/ETA（O3）、L3 接管仓库模型（O4）、XINTEG 等新节点的派单/执行路径（O5）、回归测试范围（O6）、减重后的验收/Q1 占位与 L1 兼容（O7）、返工与减重并发（O8）、Delta 重画 DAG（O9）、模块拆分判据与阈值（O10）、审批流 UI（O11）、时延/规模上限（O12）、`referenced_by` 推导边界与未覆盖告警（O13）、旧会话迁移/兼容（O14）、术语与字段命名不一致（O15）。
本方案对其中 O1/O2/O6/O7/O10/O11/O12/O14/O15 有直接回应；O3 部分回应（`descoping` 接受报告中的 `available_hours`、`estimated_remaining_hours`、`item_states`、`velocity` 等字段，但不新造 E12 遥测）；O4/O5/O8/O9/O13 列为后续阶段/残余风险，见 §12。

### 2.5 应保留的优点

- 问题诊断（模块扁平、无微结构、无显式跨模块关系）准确。
- R1~R6 风险清单与"每条风险配防线"的表达方式。
- 质量档位 + 保护区 + 契约不变量思想（Q3/Q2/Q1/Q0）。
- "硬依赖管排期，契约/仲裁边管联调与可视化"的双轨边骨架。
- 可视化的观测能力清单（进度、状态、边筛选、详情、减重预览）。
- 回执 + 单一事实源 + 版本化的工程质感。
- 复用现有基础设施（E12、E8、blob、`check_registry`、G4）的判断。

### 2.6 本方案对原报告的修正清单

1. 把"确定性 0 Token"改写成"**LLM 提议 + 确定性校验闭环 + 确定性回退**"，并真正实现。
2. 范围限定在编排层与可视化；跨层以增量契约表达；明确"全部交给执行层"需下一阶段执行层改造。
3. 现状矩阵按 F1~F7 修正（L3 已自检；合流/入库在 L2；契约版本化）。
4. 三张关键表落地：授权矩阵（§6.3）、给执行层的指令/回执契约（§7）、减重口径与 L2/L3 状态映射（§6.1）。
5. Q0 不删任务、不映射 SKIPPED、不新造状态；只改质量因子与质量指令。
6. 所有新能力可配置、可回退、有事件与 sidecar 审计；旧路径保留。

---

## 3. v6 总体设计

### 3.1 数据流

```mermaid
flowchart TD
    subgraph L1["L1 策划层"]
      H["handoff bundle（GDD/需求/契约/交互矩阵）"]
    end
    subgraph L2["L2 编排层 orchestrator（本次改动）"]
      AP["architecture_planner<br/>LLM 语义建图 / 确定性基线 + 校验 + 修复"]
      AC["architecture_compiler<br/>arch-plan → TaskRecord 图 + XINTEG"]
      E1["e1_planner.build_e1_plan v3<br/>模块组 / 组级依赖 / 联调目标"]
      DS["descoping<br/>减重规划 + 审批 + 质量指令"]
      DEL["delegation_contract<br/>delivery_directive / merge_audit_receipt"]
      EG["engine<br/>E1 派发 / E8 或委托回执审计 / XINTEG 激活 / 事件"]
      TP["topology<br/>arch-view/v1 投影"]
    end
    subgraph L3["L3 执行层（本次未改）"]
      EX["按组执行 → 交付候选产物；<br/>未来：自检/合流/入库 + 回执"]
    end
    subgraph V["可视化"]
      UI["frontend 架构视图<br/>模块 / 子任务 / 关联 / XINTEG / 减重"]
    end
    H --> AP --> AC --> E1
    DS --> E1
    AC --> DS
    E1 --> EG
    DEL --> EG
    EG -->|"E1 + 附件 + 新增顶层字段"| EX
    EX -->|"交付 / 时间压力报告 / 回执（未来）"| EG
    EG --> TP --> UI
    DS --> TP
```

### 3.2 新增契约一览

| 契约 | schema_version | 产出者 | 作用 |
|---|---|---|---|
| 架构计划 | `arch-plan/v1` | `architecture_planner` | 模块、模块内任务（微步骤/验收重点/优先级）、硬依赖、跨模块契约/仲裁、XINTEG、风险、策略摘要 |
| 架构指令（给执行层） | `arch-directive/v1` | `build_architecture_directive` | 仅本组相关的模块、任务微步骤、跨模块链接、联调目标、仲裁与护栏 |
| 执行计划 | `execution-plan/v3` | `e1_planner.build_e1_plan` | 模块化分组、组级依赖、XINTEG 归属、任务 `substeps`/`guidance_notes` |
| 质量指令 | `quality-directives/v1` | `descoping.quality_directives` | 本组任务的减重档位、质量契约、子步骤、验收重点 |
| 减重状态/提案 | `descoping/v1` | `descoping` | 档位表、提案、审批、审计历史、缺口与配额 |
| 交付指令 | `delivery-directive/v1` | `delegation_contract` | 执行层自检/合流/提交/回执的责任、字段与回退策略 |
| 审计回执 | `merge-audit-receipt/v1` | 执行层（契约已定义，执行层待实现） | 自检证据、Git 真值、目标分支与合并人 |
| 架构视图 | `arch-view/v1` | `topology._build_architecture_view` | 前端渲染所需的模块/任务/关联/联调/减重投影 |

### 3.3 文件变更清单

**新增（orchestrator）**

| 文件 | 内容 |
|---|---|
| `orchestrator/architecture_planner.py` | L2 自己的 LLM 客户端（复用 `HttpLlmClient` 风格的 OpenAI 兼容调用，不依赖 `execution_plane`）、架构上下文、提示词、确定性基线、校验归一化、修复循环、回退、持久化、`build_architecture_directive` |
| `orchestrator/architecture_compiler.py` | `compile_architecture`：把 arch-plan 写回 `TaskRecord`（`depends_on`、`guidance_notes`），生成 `XINTEG-*` 任务、`QA-FINAL` 依赖、模块级/任务级无环校验、指纹与审计说明 |
| `orchestrator/descoping.py` | 减重域逻辑：策略、状态文件读写、规划算法、授权分类、审批/驳回、`duration_overrides`、`quality_directives` |
| `orchestrator/delegation_contract.py` | 交付委托指令与回执 schema/校验/证据摘要/配置归一化 |

**修改**

| 文件 | 修改点 |
|---|---|
| `orchestrator/e1_planner.py` | 支持 v2 决策来源与 v3 架构分组；`plan_version`/`architecture_module_id`；组级任务依赖提升；XINTEG 归属；`group_is_ready`；兼容旧模板 |
| `orchestrator/engine.py` | 初始化/恢复时建图→编译→CPM；`architecture_plan.json` sidecar；`ARCHITECTURE_PLANNED`；E1 顶层新增字段；XINTEG 激活；减重触发/审批 API；委托回执接收/审计/跳过 E8；E12 自动减重；旧模式回退 |
| `orchestrator/cpm.py` | `compute_cpm(..., duration_overrides=...)`：按任务覆盖有效工时（仍加 `delay_hours`）；旧调用逐字段不变 |
| `orchestrator/topology.py` | 追加 `architecture` 投影（旧字段与旧签名不变；仅当 plan 存在时添加） |
| `orchestrator/server.py` | `GET /api/projects/<pid>/architecture`、`GET/POST /api/projects/<pid>/descoping`、`POST /api/projects/<pid>/descoping/decide`；`/topology` 透传 architecture/descoping |
| `orchestrator_runtime.yaml` | 新增 `dag_architect`、`descoping`、`delegation` 三块配置 |
| `frontend/app.js` / `index.html` / `styles.css` | 新增架构视图及其样式、视图切换默认架构视图、旧视图保留 |
| `tests/test_viz_topology.py` | 追加 `TestArchitectureTopology`（旧断言未动） |

**新增测试**：`tests/test_v6_architecture.py`、`tests/test_delegation_contract.py`、`tests/test_engine_descoping_flow.py`、`tests/test_descoping.py`、`tests/test_arch_viz_frontend.mjs`。

**v6.1 追补新增（2026-12-17 下午，见 §14）**

| 文件 | 内容 |
|---|---|
| `orchestrator/architecture_backfill.py` | 旧项目只读展示用架构回填：`build_backfill_architecture`、`is_backfill_plan`、`BACKFILL_SOURCE="legacy_backfill"`、`BOOTSTRAP`/`ACCEPTANCE` 固定模块、按 `gdd_ref` 归属既有任务、由 GDD 交互矩阵/INTEG 推导跨模块边；不写 TaskRecord、不建 XINTEG 任务 |
| `orchestrator/architect_registry.py` | DAG 架构师模型槽：`ROLE_DAG_ARCHITECT`、`ArchitectModelRegistry`（默认/模型库槽/覆盖/热更新/连通性测试/`force_mock`）、`CompositeOrchestratorRegistry`、`CliArchitectClient`、`build_architect_client`；规划实际使用模型中心选中的模型 |
| `tests/test_architecture_ui_and_model_roles.py` | v6.1 回归：backfill 只读性/不写盘、planning 状态机、HTTP 路由、ROLE_DAG_ARCHITECT 路由与设置热更新、前端 planning 状态机/只读横幅等 |

**v6.1 修改**：`orchestrator/engine.py`（`_get_architecture_display`、`get_architecture_status`、`start_architecture_planning`、`get/update/test_architect_model_settings`、`_arch_runs`）、`orchestrator/server.py`（`/architecture`、`/architecture/plan`、`/settings/architect-model`、`/settings/architect-model/test`、`/topology` 的 `planning` 兄弟键）、`orchestrator/topology.py`（`backfill/executable/backfill_mode` 字段）、`model_library.py`（`ROLE_DAG_ARCHITECT` 路由行）、`studio/server.py` 与 `studio_frontend/app.js`（模型中心展示 L2 DAG 架构师行与 27 个 agent 分组）、`frontend/app.js`/`styles.css`（planning 状态机、只读横幅、Studio 内嵌布局与 auto-fit 修复）、`tests/test_integrated_features.py`（orchestrator 路由数 1→2）、`tests/test_model_library_and_fixes.py`、`tests/test_studio_unified.py`、`tests/test_viz_topology.py`、`tests/test_arch_viz_frontend.mjs`。`orchestrator_runtime.yaml` 无需新增必填键（沿用 `dag_architect`，模型可由模型中心热切换）。

---

## 4. LLM 画模块化 DAG（问题二落地）

### 4.1 职责划分：LLM 做语义，确定性代码做合法性

| 层 | 负责 | 不负责 |
|---|---|---|
| LLM（`dag_architect` 的 `api` 模式） | 模块如何按职责/系统边界细分；每个任务拆成 2~4 个可验收微步骤；验收重点；模块间契约/仲裁/联调关系；哪些跨模块依赖是真实硬前置；策略摘要与风险 | 不能新增/删除/改名任务；不能改 `req_id/kind/gdd_ref/writable_paths`；不能自造符号；不能跳过校验 |
| 确定性校验/编译（`validate_and_normalize`、`compile_architecture`、`e1_planner`、`build_execution_plan` 规则） | 引用完整性、覆盖性、数量/长度上限、硬依赖无环、模块图无环、符号真实性、固定节点不出现、优先级与 core 规则；写回 TaskRecord；组级依赖提升；CPM | 不做语义判断；不因 LLM 失败而中断 |

这是一个"提议—验证—修复—回退"闭环，不是"让模型直接改仓库"。

### 4.2 输入上下文 `build_arch_context`

从 `handoff` bundle 与确定性基线抽取：每个 GDD 模块（`gdd_ref`、标题、核心度、`priority`、`lead_pillars`）、每个生产任务（`task_id` = `req_id`、`kind`、标题、交付物摘要、`acceptance_criteria`、状态事件/消费事件）、允许的符号集合（`ST_*`、`EVT_*`、`IN_*` 等，只来自 bundle）、`system_interaction_matrix` 的交互对与理由、`min_modules_for(task_count, gdd_count)` 下界、输出 schema 文本。

`min_modules_for`：`task_count < 8 或 gdd_count < 2` 时 `max(2, gdd_count)`；否则 `gdd_count + max(1, gdd_count // 3)`。目的：**至少按 GDD 再细分一层**，避免"整个项目直接拆成几个平行模块"或"一个 GDD 一个大模块"。

### 4.3 输出结构（`arch-plan/v1`）

```jsonc
{
  "schema_version": "arch-plan/v1",
  "source": "llm" | "deterministic",
  "strategy_summary": "2~3 句：如何按模块/职责拆分、哪些模块有强关联、为什么",
  "modules": [
    {"module_id": "M01", "gdd_ref": "GDD-MECH", "title": "核心机制层", "pillar": "SYS",
     "priority": "P0", "core": true, "summary": "...", "task_ids": ["SYS-001", "SYS-002"]}
  ],
  "tasks": [
    {"task_id": "SYS-001", "module_id": "M01", "gdd_ref": "GDD-MECH", "kind": "SYS",
     "title": "...", "priority": "P0",
     "substeps": ["步骤1（可执行、可验收）", "步骤2", "步骤3"],
     "acceptance_focus": ["验收重点1", "验收重点2"],
     "rationale": "为什么归此模块/为何这样拆",
     "depends_on": ["TECH-001"]}
  ],
  "cross_links": [
    {"link_id": "L01", "from_task": "SYS-001", "to_task": "NAR-002",
     "kind": "contract", "symbols": ["EVT_PLAYER_HIT"], "rationale": "...", "hard": false}
  ],
  "arbitration": [
    {"participants": ["SYS-001", "AUD-001"], "constraint": "同一事件同一帧只结算一次", "source": "system_interaction_matrix"}
  ],
  "xintegr": [
    {"node_id": "XINTEG-01", "title": "核心机制 × 叙事 联调", "module_ids": ["M01", "M03"],
     "trigger_task_ids": ["SYS-001", "NAR-002"], "depends_on": ["SYS-001", "NAR-002"],
     "symbols": ["EVT_PLAYER_HIT"], "checks": ["...", "..."], "rationale": "..."}
  ],
  "risks": ["..."],
  "lead_pillars": ["SYS", "ART"]
}
```

**硬约束（生成提示词 + 服务端校验双重保障）**

- 每个生产任务出现且仅出现一次；不得新增/删除/改 ID；`module_id` 必须存在；`gdd_ref` 与源任务一致，**不跨 GDD 挪任务**。
- 模块可以比 GDD 更细；一般 2~6 个任务/模块（不强制上限到 6 之外）；模块数 ≥ `min_modules_for`；`TECH-001`、`INTEG-*`、`QA-FINAL` 不得出现在 plan 中。
- `substeps` 2~4 条（校验允许 2~6）；`acceptance_focus` 1~3 条（上限 6）；每条必须是非空具体文本（禁止"完成即可"类空话）。
- `depends_on` 只能指向真实生产任务；保留基线中必要的 `TECH-001` 硬前置；不出现 `TECH-001` 以外的自环；硬依赖图必须无环；模块图（模块之间因任务硬依赖形成的图）必须无环。
- `cross_links.kind ∈ {contract, arbitration}`；`symbols` 必须是 bundle 中真实存在的 `ST_*/EVT_*/IN_*`，且与相关任务的产出/消费不矛盾；每条 `system_interaction_matrix` 交互对必须有对应 `cross_links` 与 `arbitration`（若输入有交互矩阵）。
- 每个跨模块交互/契约必须被至少一个 `XINTEG` 覆盖；`XINTEG` 的 `trigger_task_ids` 非空、来自不同模块、存在；不出现未知模块/任务/符号。
- `xintegr.node_id` 统一以 `XINTEG-` 开头、按 `XINTEG-01..` 编号；重复/非法由校验拒绝。

### 4.4 校验—修复—回退闭环

```mermaid
flowchart LR
    A[build_arch_context] --> B{配置 mode}
    B -->|off| C[不启用 v6 架构<br/>旧行为]
    B -->|deterministic| D[deterministic_plan]
    B -->|api / mock| E[LLM 调用<br/>OpenAI 兼容 /v1/chat/completions]
    E -->|网络/HTTP/JSON 失败| R[错误信息入 meta.errors]
    E --> F[validate_and_normalize]
    F -->|hard errors| G{修复轮 < max_repair_rounds?}
    G -->|是| H[把错误清单回传模型<br/>要求只输出修正后的完整 JSON]
    H --> E
    G -->|否| R
    F -->|通过| I[llm_quality_errors 软质量检查]
    I -->|无| J[采用 LLM plan<br/>source=llm]
    I -->|有且还可修| G
    I -->|否| R
    R --> D2[回退 deterministic_plan<br/>source=deterministic + fallback_reason]
    D2 --> K[save_architecture + ARCHITECTURE_PLANNED]
    J --> K
```

- **修复**：把校验器给出的 `errors`（带字段路径与原因）拼进下一轮用户消息，要求模型输出**完整修正版 JSON**；最多 `max_repair_rounds` 轮（默认 2）。
- **硬错误 vs 软质量**：硬错误（未知 ID、漏任务、成环、非法符号、非法 JSON/结构、模块数不足、微步骤过短等）拒绝；软质量（`llm_quality_errors`，如泛泛的 substeps、硬依赖过多等）先尝试修复，修不掉则回退确定性图，避免把"合法但敷衍"的图当真。
- **回退**：任何异常/超时/无效输出都回退 `deterministic_plan`，`meta.source="deterministic"`、`fallback_reason` 写清原因、`errors` 列表保留；**不抛异常、不阻塞建项目**。
- **结果对象**：`ArchitecturePlanResult(plan, meta)`；`meta` 记录 `source/model/provider/attempts/repaired/fallback_reason/latency_ms/usage/errors/warnings/prompt_hash/plan_hash`（不同版本字段略有差异，以 `to_file_payload()` 为准）。
- **持久化**：`<state_root>/<project_id>/architecture_plan.json`（含 plan + meta）；sidecar 在重启后加载；变更走新版本覆盖并记录 `ARCHITECTURE_PLANNED` 事件。

### 4.5 配置（`orchestrator_runtime.yaml` → `dag_architect`）

| 键 | yaml 当前值 | 代码默认 | 说明 |
|---|---|---|---|
| `mode` | `api` | `off` | `off`（不建 v6 架构）｜`deterministic`（不调 LLM）｜`api`（真实模型）｜`mock`（测试/离线假响应） |
| `enabled` | `true` | `false` | 与 `mode != off` 联合生效 |
| `provider` | `magpie` | `magpie` | 仅作标识与配置读取 |
| `model` | `auto/glm-5.4` | `auto/glm-5.4` | OpenAI 兼容模型名 |
| `api_base` | `http://127.0.0.1:3425/v1` | — | L2 自己的 LLM 入口（不读 L3 模型池） |
| `api_key_env` | `MAGPIE_API_KEY` | — | 环境变量名；缺 key 时记录错误并回退（不崩） |
| `timeout_sec` | `120` | `120.0` | 单次 LLM 调用超时 |
| `max_tokens` | `6144` | `6144` | 输出 token 上限（模块化 JSON 较长，低于此值易截断） |
| `temperature` | `0.2` | `0.2` | 低随机性；不保证跨次完全一致 |
| `max_attempts` | `1` | `1` | 每次 LLM 调用的传输重试次数 |
| `max_repair_rounds` | `2` | `2` | 校验失败后的修复轮数上限 |
| `fallback` | `deterministic` | `deterministic` | 回退策略 |
| `record_plan` | `true` | — | 是否落 sidecar |

> 说明：`api_base` 指向本地 magpie 网关；这是 L2 自己的调用路径，不复用 L3 的模型池（`execution_plane/ai.py`），因此不改执行层。生产部署需设置 `MAGPIE_API_KEY` 并确保 `3425` 网关可用；否则自动回退确定性基线，项目仍可运行。

### 4.6 确定性基线 `deterministic_plan`（不只是"4 个平行模块"）

当 `mode=deterministic` 或 LLM 回退时使用。它**不是**直接把项目拆成四个平行模块，而是：

1. 以每个 GDD 为单位，`_deterministic_module_slices` 按职责把该 GDD 的任务切成"系统机制/叙事场景/美术/音频"等 1~4 个**子模块**（只有一个职责时不强行拆）；多片时标题为 `"<职责>｜<GDD 标题>"`，`module_id` 依次 `M01..`，保留 `gdd_ref`、`pillar`、`priority`，`core = (priority == "P0" 或 pillar ∈ lead_pillars)`。
2. 每个任务生成默认 `substeps`（按交付物类型）与 `acceptance_focus`（取交付物验收重点），补默认 `rationale`。
3. `_derive_relations` 从 `system_interaction_matrix` 与契约符号派生 `cross_links`（contract/arbitration）、`arbitration`、`xintegr`（每个跨模块交互对一个联调节点，`trigger_task_ids` 为双方相关任务）与 `risks`。
4. 任务 `depends_on` 保留 Baseline 真实依赖（含 `TECH-001`），不新增跨模块硬依赖——**默认不制造组级串行**；模块关联由 `cross_links` + `arbitration` + `xintegr` 承载。

它能保证图合法、可运行、关联可见，但语义细度不如 LLM；这就是回退的代价与安全网。

### 4.7 风险与对策（问题二相关）

| 后果 | 解决方案 | 残余风险 |
|---|---|---|
| LLM 幻觉/漏任务/成环 | 白名单输入 + 只允许重排与关联 + 服务端校验 + 修复；失败回退确定性图 | 回退图较粗；已记录 `fallback_reason` 并在事件/GET /architecture 中可见 |
| 输出不是合法 JSON/被截断 | `max_tokens 6144`；只取 JSON；解析失败记错误并修复/回退 | 超大项目可能截断 → 回退；后续可按模块分次生成 |
| 模块数/拆分不够细或过度细 | `min_modules_for` 下界、单模块任务数上限 6、LLM 提示"单模块≤6 任务尽量 2~5"；软质量检查 | 不是硬性最优；可在 G1/人类审阅时改提示或换模型参数 |
| 跨模块硬依赖过多导致整组串行 | 提示词规则"硬依赖克制、只写真实数据/契约前置、跨模块尽量用 XINTEG+软关联"；`llm_quality_errors` 对过多硬依赖做软检查；校验无环 + 模块图无环 | 无法完全阻止"语义上确实硬"的跨模块依赖；E1 组级提升会串行两模块组；见 §5.3 |
| 每次生成不同、CPM/测试不稳定 | `temperature 0.2`；`plan_hash`、原始 meta 记录；测试使用 `deterministic`/mock；失败回退 | 跨次非确定仍存在；审计可追溯，不承诺逐字节复现 |
| 成本/时延/密钥 | L2 独立配置 `timeout_sec 120`、`max_tokens 6144`、`max_attempts 1`、修复≤2 轮；传输类失败（HTTP/超时/空响应）**立即回退**、不再占用修复轮次；缺 key 回退 | LLM 正常时最坏仍为 1+2 次调用（校验失败修复场景）；网关挂起时最坏 ≈ `max_attempts × timeout_sec`（120s），实测修复前为 487.6s；可由 `mode=deterministic` 完全关闭 |
| 提示注入（handoff 文本） | bundle 内容仅作为数据进入提示；输出仅按 schema 解析；不执行模型给出的任何指令/代码；所有 ID 与符号必须存在于 bundle | 模型仍可能被诱导输出无用内容 → 校验/软质量检查/回退兜底 |

---

## 5. 模块化编译、E1 plan v3 与模块关联

### 5.1 `compile_architecture`：把 arch-plan 变成可执行图

`orchestrator/architecture_compiler.py`：

1. **生产任务**：保留 `task_id`（= `req_id`）、`kind`、`gdd_ref`、`writable_paths`、`priority`；用 plan 的 `depends_on` 重写硬依赖（规范化：非 `TECH-001` 生产任务补 `TECH-001` 为硬前置，保留原基线依赖中必要的组合）；把 `guidance_notes` 追加"所属模块 + 微步骤列表 + 验收重点 + 任务意图/理由"。`role/stage` 等原字段不动。
2. **联调节点 `XINTEG-*`**：生成 `TaskRecord`，`kind=TaskKind.INTEG`，`writable_paths=[]`，`estimate_hours=2.0`，`priority="P1"`，L2-only 不派发；`depends_on` = 各 `trigger_task_ids`（任务级触发）；不进入 L3 的 E1 组。
3. **`QA-FINAL`**：把 `depends_on` 追加全部 `XINTEG-*`（联调未完成不能最终验收）；保留原有对生产/INTEG 的依赖。
4. **无环校验**：任务级 `depends_on` 图无环 + 模块级图（模块之间有跨模块任务硬依赖时）无环；不通过则抛 `OrchestratorError`（这属于编译期硬错误，不会静默）。
5. **辅助**：`architecture_task_edges(plan, graph)`、`architecture_fingerprint(plan)`、`describe_execution_contract(plan)`（审计用：声明哪些 E1 结构不变、哪些是新增顶层字段）。
6. **事件/记录**：新项目初始化时 `plan_architecture → compile_architecture → compute_cpm` 并持久化，`ARCHITECTURE_PLANNED`。

### 5.2 E1 plan v3（`e1_planner.build_e1_plan`）

- **分组**：生产任务按 arch-plan 的 `(module_id, gdd_ref)` 聚合为模块组；`group_id` 保持 `G-<...>` 兼容格式；每组记录 `architecture_module_id`；`TECH-001` 仍为唯一 BOOTSTRAP 组；`QA-FINAL` 为最终组。
- **组级依赖**：`_propagate_group_dependencies` 把任务级跨组依赖抬升为组级 `depends_on`；`group_is_ready` 新增对 XINTEG 联调目标已激活（`XINTEG_VERIFIED`）的检查——若某组任务硬依赖 `XINTEG-*`（一般不会，XINTEG 只在 QA 之前），则等待其激活。
- **联调目标归属**：每组带 `xintegr_targets`（由 arch-plan 的 `xintegr` 中 `trigger_task_ids` 与本组交集决定）；`QA-FINAL` 组等待全部 XINTEG。
- **任务上下文**：`attachment.task_contexts[*].guidance_notes` 追加微步骤/验收重点；`entry` 维持旧字段并新增 `architecture_module_id` 等可选键。
- **协议版本**：`plan_version` 为 v3（新项目）；v2/v1 旧模板仍能编译（`_auto_full_groups` / `_configured_groups` 逻辑保留，旧测试通过）。
- **兼容性**：`execution_plane/plan.py` 不识别 `architecture_module_id`/`XINTEG` 也不影响：XINTEG 不派发；生产组仍是 `SYS/NAR/ART/AUD` 且同 `gdd_ref`；bootstrap 仍是 `TECH-001`。`INTEG-<gdd_id>` 仍由 E8 完成时置位，旧逻辑不变。

### 5.3 跨模块关联如何真正产生作用（而不只是虚线）

| 关联类型 | 进入哪里 | 是否影响排期 | 作用 |
|---|---|---|---|
| 任务硬依赖（`depends_on`，含 LLM 给出的跨模块硬依赖） | `compile_architecture` → TaskRecord → CPM/PERT → E1 组级依赖提升 | **是**（可能让两个模块组串行） | 真实数据/契约前置关系，必须等待 |
| `contract_link`（契约边：`EVT_*/ST_*/IN_*` 符号） | `arch-directive.cross_module_links`、E1 顶层、`topology.architecture.cross_links`、前端边与详情 | 否（不直接进 Kahn/CPM） | 告诉执行层"A 的产出被 B 消费"、联调检查点检查哪些符号；前端显示满足/待满足/阻塞 |
| `arbitration_link`（仲裁约束） | `arch-directive.arbitration`、`topology.architecture.arbitration`、E1 顶层 | 否 | 约束同帧结算/优先级等，作为联调必测边界与验收提示 |
| `XINTEG` 联调节点 | 独立 `TaskRecord`（L2-only）、`QA-FINAL` 硬依赖、`trigger_task_ids` 任务级触发、E1 的 `xintegr_targets`、前端 XINTEG 卡 | 间接：阻塞 `QA-FINAL` | 触发任务全部 SUCCEEDED → `_activate_xintegr_locked` 置 SUCCEEDED 并发 `XINTEG_VERIFIED`；联调是否"通过"依 trigger 提交判定，见 §5.4 |

**为什么契约/仲裁边不直接进 CPM/Kahn**：契约边允许双向（A 产出事件、B 消费；B 的产物也可能被 A 反向消费），直接作为硬依赖会产生环或把全部模块串成一条链，抵消并行与减重空间（评审 C2/T4）。v6 用"硬依赖管排期 + 软关联管联调 + XINTEG 任务级门禁"双轨制。**代价**：如果某个真实阻塞没有被 LLM 判为硬依赖，代码并行不会等待它，只会在 XINTEG 处被检查点兜住；这是有意的取舍，需在验收/联调阶段确认。

**组级串行风险（T3）**：若 LLM 给出 A 模块任务 → B 模块任务的硬依赖，E1 会把整组 A、B 串行。缓解：提示词要求克制；软质量检查；计划/架构页可见硬边与模块依赖；必要时人工调整（修改 arch-plan 或重新生成）。未做"任务级派单绕过组级提升"（会动到 L3 派单模型，超出本期）。

### 5.4 XINTEG 的真实语义与限制（必须如实理解）

- XINTEG 是**编排层的联调检查点与责任清单**，不是实际执行集成测试的 runner。它的完成条件：所有 `trigger_task_ids` 均为 `SUCCEEDED`（由已交付提交推进）；届时 `_activate_xintegr_locked` 把它们置 SUCCEEDED、写 `verification_payload`（触发任务、提交、符号/检查项摘要）、发 `XINTEG_VERIFIED` 事件，并解除 `QA-FINAL` 的前置。
- 它**不会**自动运行跨模块测试、不会替执行层做集成验证。联调检查项（`checks`）与涉及符号会随 `arch-directive.xintegr_targets` 与 E1 的 `delivery_directive.coordination` 下发给执行层，要求在各组自检与 QA 阶段执行；最终是否真的联调通过，仍由 L3/CI + QA 验收负责。
- 若旧项目/旧会话没有 XINTEG TaskRecord，前端显示"未生成"（`MISSING`）而不是报错；不阻塞旧流程。
- 若 LLM 生成的 XINTEG 覆盖不全，校验会检查覆盖关系；回退图由 `_derive_relations` 按交互矩阵全量生成。
- v6.4 R-02 增补：XINTEG 联调路径现在是"垂直切片（pilot profile）"的锚点——架构计划顶层 `pilot_profile`
  声明一条跨模块交互路径 + 任务依赖闭包 + 交付清单/预算/退出标准；E1 计划顶层 `pilot` 记录切片组/扩面组；
  `dispatch_ready_groups` 在切片验收通过前不给扩面组派发授权（显式 `waiting_pilot`/`pilot_failed`/`pilot_pending_approval`/
  `pilot_budget_exceeded`/`pilot_exit_criteria_unmet` 停因），通过后按既有依赖释放。详见 `docs/r02_vertical_slice_pilot_gate.md`。

### 5.5 对执行层的实际影响（本期）

- 生产任务仍是 4 类 `SYS/NAR/ART/AUD`，`task_id` 仍为 `req_id`，`writable_paths` 不变 → L3 现有执行逻辑不变。
- `TECH-001`、`INTEG-<gdd>`、`QA-FINAL` 名称保留；XINTEG 不派发。
- E1 多了顶层字段（`architecture_directive`、`quality_directives`、`delivery_directive`、`capabilities`）与附件里更丰富的 `guidance_notes`；旧 L3 `execution_plane` 的 E1 解析对未知顶层字段忽略、只读既有字段，因此仍可运行（回归测试覆盖）。
- 详细"给执行层的是什么"见 §7。

---

## 6. 动态减重与分级授权（问题一落地）

### 6.1 触发、输入与"未开工"口径

- **入口**：
  - 自动：E12 时间压力报告到达且含数值型 `available_hours`（>0）与 `estimated_remaining_hours`（≥0）时，`engine._maybe_auto_descope_locked` 自动规划；`DESCOPING_PLANNED`（`within_budget`/`invalid_report` 不发）。
  - 手动：`POST /api/projects/<pid>/descoping`（人类导演/外部系统）；`GET` 查询当前状态与待审批；`POST /api/projects/<pid>/descoping/decide` 审批/驳回。
  - 直接调用：`engine.request_descoping(...)`、`engine.decide_descoping(...)`、`engine.get_descoping(...)`、`engine.get_architecture(...)`。
- **报告字段**：`available_hours`、`estimated_remaining_hours` 必填数值；`item_states` 可选字典（L3 任务项状态）；`velocity`、`bottleneck_disciplines` 等可透传/记录，用于提示；非法报告 → `invalid_report`，**不改任何 tiers/proposals**。
- **"尚未开工"口径（C5 修正）**：
  - L2 侧：任务状态必须为 `PENDING` 或 `READY`；
  - L3 侧：若报告给了 `item_states`，`item_states.get(tid, "QUEUED") == "QUEUED"`；未上报的任务按 `QUEUED`（尚未认领）；`EXECUTING/SUBMITTED/SCREENING/APPROVED/...` 一律不可减；
  - 若报告没给 `item_states`，仅按 L2 状态判断（兼容旧 E12；此时存在"L2 以为未开工、L3 已认领"的窗口，建议执行层必须上报任务级 `item_states`，见 §7.4/§10）。
  - 在任何在途状态的已减重任务不被回滚/重降；减重不回退已开始任务。
- **保护**：`TECH`、`INTEG`（含 `XINTEG`）、`QA_FINAL` 永不减；`P0` 永不减；`estimate_hours<=0` 不可减；`core` 模块任务最多降到 Q2。

### 6.2 质量档位与效果

| 档位 | 含义 | `hours_factor` | 对 CPM/工期 | 对执行层 | 验收 |
|---|---|---|---|---|---|
| Q3 | 完整交付（默认） | 1.0 | 原工时 | 无减重指令 | 原验收 |
| Q2 | 轻度减重 | 0.8 | 有效工时 ×0.8（`delay_hours` 仍追加） | `quality_directives`：`quality_contract`、`instructions`、保留的 `substeps`/`acceptance_focus` | 核心功能/接口/验收重点仍在；可减少打磨、边角内容、非关键表现 |
| Q1 | 大幅减重 | 0.55 | ×0.55 | 同上，指令更强：必须保留契约与接口兼容、加载安全；减少内容量与次要玩法 | `CONTRACT_PRESERVED`：契约不删、加载/场景安全；只保证最小可用 |
| Q0 | 延后/裁剪（保留占位） | 0.25 | ×0.25 | 极简占位/空实现声明，**任务不删、契约不删**；验收重点是"核心玩法链路仍可运行、契约符号仍存在" | 不映射 `SKIPPED`，不触发 `skip_waive`；是否真正延后由后续 QA/E8 判定 |

- 档位只通过两处生效：① `descoping.duration_overrides(architecture, state)` → `compute_cpm(..., duration_overrides=...)`（影响 CPM/关键路径/派单优先级计算）；② `quality_directives(...)` 放进 E1 顶层（影响执行层怎么干与验收）。**不删除任务、不改 TaskKind、不改 writable_paths、不改契约文件。**
- Q0 可达性：默认每任务最多 2 步（Q3→Q2→Q1）到不了 Q0；本仓库 `orchestrator_runtime.yaml` 已设 `max_steps_per_task: 3`，才能 Q3→Q2→Q1→Q0（或中间人工步数累计）。这是有意让 Q0 更慎重；代码默认仍 2。
- 其他策略默认值：`max_descoped_ratio 0.35`、`max_q0_ratio 0.1`、`auto_priorities ["P2"]`、`q0_requires_human true`、`protect_core_below "Q2"`、`protected_kinds ["TECH","INTEG","QA_FINAL"]`。

### 6.3 分级授权矩阵（AUTO / HUMAN / FORBIDDEN）

> 以下为实际代码 `descoping._Planner` 的判定顺序（`orchestrator/descoping.py:1102-1192`），不是纸面承诺。

**先判 FORBIDDEN（任一命中即禁止）**

| 条件 | 结果 |
|---|---|
| 任务不在 session / 未知任务 / 已是 Q0 | FORBIDDEN |
| 硬保护：`kind ∈ {TECH, INTEG, QA_FINAL}` 或 `task_id` 以 `XINTEG-` 开头 | FORBIDDEN |
| 优先级 `P0` | FORBIDDEN |
| 优先级不在 `{P1, P2}`（缺失/其他） | FORBIDDEN |
| `architecture` 无有效 `estimate_hours`（≤0） | FORBIDDEN |
| `core=true` 且目标档位低于 `protect_core_below`（默认 Q2，即 Q1/Q0） | FORBIDDEN（错误信息含模块） |
| 本任务累计降档步数 +1 > `max_steps_per_task` | FORBIDDEN |
| 全局累计步数 +1 > `总步数上限`（生产任务数 × 每任务步数） | FORBIDDEN |
| 当前 Q3 且离开 Q3 的生产任务数 +1 > `quota_max = floor(max_descoped_ratio × 生产任务数)` | FORBIDDEN（减重配额满） |
| 目标 Q0 且 Q0 数 +1 > `q0_cap = max(1, ceil(max_q0_ratio × 生产任务数))` | FORBIDDEN |

**再判授权（合格候选）**

| 条件 | 授权 |
|---|---|
| 目标档位 = Q0 且 `q0_requires_human=true` | **HUMAN**（任何 Q0 都需审批，先于优先级判断） |
| 否则任务 `priority ∈ auto_priorities`（默认 `["P2"]`） | **AUTO** |
| 否则（P1，或 P2 被移出 auto 列表） | **HUMAN** |

**含义**：Q3→Q2 或 Q2→Q1 对 P2 自动；P2 core 因保护最多到 Q2（Q3→Q2 自动，Q2→Q1 禁止）；P1 的每次降档需人工；任何 Q0 需人工。P0 永不减，不存在"P0 装饰自动/人工"的歧义。排序（候选优先级）：P2 非核 → P1 非核 → P2 核 → P1 核；同档按任务 ID 稳定排序。

### 6.4 算法：按真实关键路径收益迭代

`plan_descoping(session, architecture, report, *, config, state, now)`（纯函数，不写盘）：

1. 校验报告 → `invalid_report` 直接返回（不改 tiers/proposals）。
2. 用当前 `state.tiers` + 待审批提案（pending）合并成"已计划档位"；计算当前 CPM（`compute_cpm` 于任务副本上，含 `duration_overrides`），得到 `cp_before`、`gap_before_hours = estimated_remaining_hours - available_hours`。
3. 若 `gap_before <= 0` → `within_budget`：不降档；把旧的 pending 提案标 `superseded`（若存在）；不产生新提案。
4. 循环（每轮最多降一档）：
   - 枚举有资格任务（未开工 + 合法 + 未达上限）；
   - 对每个"再降一档"的候选，试算新有效工时后**重算 CPM**，收益 = `cp_before - cp_after`（若 ≤0 视为无关键路径收益，不优先）；同时得到新缺口 `gap = estimated - cp_after - available`；
   - 按"能闭合缺口/收益/授权/优先级"挑选最优（AUTO 优先应用；HUMAN 进 pending；具体选择与平局规则见 `_pick_best`）；
   - 应用 AUTO 档位 → 更新 tiers、记录 applied、重算；HUMAN 候选不应用实际工时，但在"模拟缺口"里计入 pending 的潜在收益；
   - 直到 `residual_gap_hours <= 0`（含待审批的潜在收益）或候选耗尽。
5. 结果 `status`：
   - `within_budget`：当前 + 已应用（及必要 pending）即可满足；
   - `awaiting_approval`：AUTO 已应用后仍不够，但存在 HUMAN pending 提案（已生成 `proposal`，`proposal_id` 可审批）；
   - `cannot_meet`：AUTO 用尽、无可行 HUMAN 候选或配额/步数触顶后仍不够，给出 `residual_gap_hours` 与原因（需人工决策：放宽配额/延期/缩范围/加资源）；
   - `invalid_report`：报告不合法。
6. 输出关键字段：`gap_before_hours`、`gap_after_hours`（仅 AUTO 后）、`residual_gap_hours` / `projected_gap_after_hours`（AUTO+pending 后）、`available_hours`、`estimated_remaining_hours`、`cp_before_hours`、`cp_after_hours`、`applied[]`（task_id/from/to/authorization/cp_gain_hours/...）、`pending[]`、`proposal`、`message`、`pending`（人工候选动作）。
7. 写盘：engine 负责 `save_state(state_root, project_id, new_state)` → 原子写 `<state_root>/<project_id>/descoping_state.json`；`DESCOPING_PLANNED`。审批：`approve_proposal/reject_proposal`（engine 落盘 + `DESCOPING_APPROVED`/`DESCOPING_REJECTED` + 重算 CPM + 保存 session）；批准时可按 `task_ids` 部分批准；非法/已处理提案幂等/报错按实现。
8. 去重：同一候选集合重复规划复用旧 pending 提案（不刷 `seq`）；状态 `superseded` 处理旧提案。

### 6.5 审批 API、事件与可视化

- REST（`orchestrator/server.py`）：
  - `GET /api/projects/<pid>/architecture` → `{project_id, spec_version, enabled, plan, meta}`（未启用 `enabled:false, plan:null`）。
  - `GET /api/projects/<pid>/descoping` → `{state, pending_proposals, summary, ...}`。
  - `POST /api/projects/<pid>/descoping`（body=报告）→ 规划（不自动写 session 任务状态，只更新减重状态与 CPM）。
  - `POST /api/projects/<pid>/descoping/decide`（body 含 `proposal_id`、`approve`、可选 `task_ids`）→ 审批/驳回。
  - `GET /api/projects/<pid>/topology` 的 `architecture` 中包含 `tiers`、`descoping` 投影。
- 事件：`DESCOPING_PLANNED`、`DESCOPING_APPROVED`、`DESCOPING_REJECTED`（payload 含 status、proposal_id、缺口、applied 概要、pending 数、message）。
- 前端：任务/模块显示 `quality_tier` 徽标（Q3 完整交付/Q2 轻度减重/Q1 大幅减重/Q0 延后/裁剪）与 `descoped` 标记；架构视图显示"待审批提案 N"、提案列表（状态 待审批/已批准/已驳回、变化明细）。**未接审批按钮 / 未调用 `/descoping*`**（见 §8.4）。

### 6.6 给执行层的减重信息是什么

- E1 顶层 `quality_directives`（`quality-directives/v1`），按本组任务过滤：每个 `tier != Q3` 的任务含 `tier/from/factor/quality_contract/substeps/acceptance_focus/instructions/...`，外加 `summary`/`notes`。它不替代任务本身，而是告诉执行层"这一档该做到什么程度、哪些必须保留（接口/契约/加载安全/验收重点）、哪些可以省"。
- E1 附件中的 `task_contexts[*].guidance_notes` 仍含微步骤与验收重点；`architecture_directive.tasks[*]` 提供任务级 `substeps/acceptance_focus/rationale`，便于按组执行。
- 减重不通过"删任务/改任务状态"传达，不调用 L3 新指令（不新增 `WEIGHT_REDUCE` 之类的 L3 协议）——这是为遵守"只改编排层"；档位与指令是附加数据，旧 L3 忽略也不破坏执行。

### 6.7 风险与对策（问题一相关）

| 后果/风险 | 解决方案 | 残余风险/限制 |
|---|---|---|
| 减重收益按工时线性估算不准、关键路径转移 | 每步重算 CPM、按 `cp` 收益排序；`duration_overrides` 只对未开工任务；测试覆盖"关键路径转移" | 估算是静态模型；实际工期受执行层能力与并行度影响；不能保证真实省出等量时间 |
| 执行层为减重虚报时间/调度差 | 授权/配额/保护限制；只降质不删任务；要求报告数值且有 `item_states`；可审计事件 | 没有独立交叉验证（Git/claim 时间/历史基线）；后续补反欺诈校验 |
| 减重与任务被认领竞态 | 减重判定用 L2 `PENDING/READY` + L3 `QUEUED`；未开工才可减；在途任务不重降 | 若执行层不上报 `item_states`，L2 只能按 L2 状态；建议强制上报 |
| 不改 L3 则档位不影响旧执行层行为 | `quality_directives` 通过 E1 顶层下发；`guidance_notes` 已细化；本期由人工/执行层按指令执行 | 旧 L3 不认识 `quality_directives`，减重收益可能只体现在 CPM/排期上，不自动改变其产出质量；需执行层适配 |
| 配额/步数触顶仍不够 | 返回 `awaiting_approval` / `cannot_meet` + `residual_gap_hours` + 原因；不自动放宽 | 需要人工决定延期/缩范围/加资源；不会自动"变出"时间 |
| Q0 质量/契约断裂 | Q0 不删任务、不映射 SKIPPED；`CONTRACT_PRESERVED` 要求保留契约符号/接口；core 模块永远到不了 Q0；P1/Q0 人工审批；Q0 配额 ≤10% | Q0 是"降质保底"而非真正延后；若执行层把 Q0 当不做，QA/E8 仍可能失败——需要验收时明确 |
| 失败回滚/并发审批 | 纯函数 + 状态文件原子写；重复规划复用 pending；`superseded` 标旧提案；审批按 `task_ids` 局部生效 | 未实现多审批人并发冲突控制（单导演假设）；未与 L3 任务状态做严格 CAS |
| 质量档位与任务状态不一致 | 档位不影响 TaskStatus；减重不写 session 任务状态；只在 CPM/指令/展示层生效 | 可视化里"已完成任务显示减重徽标"是历史事实（之前减过），需理解为历史记录 |

---

## 7. 修改后，我们给执行层的到底是什么（重点）

> 答案分三层：**① 现在就在 E1 里下发的数据**；**② E1 里的"交付契约"要求执行层做什么、回什么**；**③ 本期没做、下一阶段需要执行层配合实现的**。

### 7.1 E1 包：既有结构 + 新增顶层字段

E1 仍是原来的事件 `group_dispatched`（`e1_payload` + `attachment`）。**既有部分不变**：

```jsonc
{
  "group_id": "G-...",
  "group_kind": "production",
  "authorization_id": "...",
  "revision_seq": 1,
  "manifest": {"authorization_id": "...", "revision_seq": 1, "groups": [/* 本组 entry：task_ids、gdd_ref、group_kind、architecture_module_id、xintegr_targets、... */]},
  "budget_slice": {"calls_cap": ..., "cost_cap": ..., "per_attempt_call_cap": ...},
  "reuse_groups": [...],
  // —— v6 新增顶层字段（仅当架构计划启用时）——
  "architecture_directive": { /* arch-directive/v1，见 7.2 */ },
  "quality_directives": { /* quality-directives/v1，见 7.2 */ },
  "delivery_directive": { /* delivery-directive/v1，见 7.3 */ },
  "capabilities": ["arch-directive/v1", "quality-directives/v1", "delivery-directive/v1"]
}
```

`attachment` 保留原键（`handoff_dir`、`engine_plugin_id`、`baseline`、`head_commit`、`tech_commit`、`external_tasks`、`write_scopes`、`task_contexts`），其中 `task_contexts[*].guidance_notes` 追加了"所属模块 + 微步骤 + 验收重点 + 理由"。旧 `execution_plane` 只读取它认识的字段，未知 E1 顶层字段不报错（回归测试 + 代码核对）。

### 7.2 `architecture_directive`（`arch-directive/v1`）与 `quality_directives`

**`architecture_directive`**（按本组切片）：

```jsonc
{
  "schema_version": "arch-directive/v1",
  "module_ids": ["M01"],
  "modules": [{"module_id": "M01", "gdd_ref": "GDD-MECH", "title": "...", "pillar": "...", "priority": "...", "core": true, "summary": "...", "task_ids": ["SYS-001","SYS-002"]}],
  "tasks": [{
    "task_id": "SYS-001", "module_id": "M01", "gdd_ref": "GDD-MECH", "kind": "SYS",
    "title": "...", "priority": "P0",
    "substeps": ["...", "..."], "acceptance_focus": ["..."], "rationale": "...", "depends_on": ["TECH-001"],
    "group_id": "G-..."
  }],
  "cross_module_links": [{"link_id": "L01", "from_task": "SYS-001", "to_task": "NAR-002", "kind": "contract", "symbols": ["EVT_PLAYER_HIT"], "hard": false, "rationale": "..."}],
  "xintegr_targets": [{"node_id": "XINTEG-01", "title": "...", "module_ids": ["M01","M03"], "task_ids_in_group": ["SYS-001"], "trigger_task_ids": ["SYS-001","NAR-002"], "symbols": ["EVT_PLAYER_HIT"], "checks": ["..."], "rationale": "..."}],
  "arbitration": [{"participants": ["SYS-001","AUD-001"], "constraint": "...", "source": "..."}],
  "strategy_summary": "...",
  "lead_guardrails": ["接口保持稳定直至联调节点通过", "不要越出 writable_paths", "契约符号不能删/改名"]
}
```

**`quality_directives`**（`quality-directives/v1`，按本组 `task_ids` 过滤；只列 `tier != Q3` 的任务）：

```jsonc
{
  "schema_version": "quality-directives/v1",
  "tiers": {
    "NAR-002": {
      "tier": "Q2", "from": "Q3", "factor": 0.8,
      "quality_contract": "Q2_LIGHT",           // 档位质量契约（Q2/Q1/Q0 各有要求）
      "substeps": ["..."], "acceptance_focus": ["..."],
      "instructions": ["保留核心玩法与契约接口；减少非关键打磨与内容量", "..."],
      "...": "其余字段以实现为准"
    }
  },
  "summary": {"...": "各档位数量/说明"},
  "notes": ["..."]
}
```

**执行层拿到这些之后应该做什么**（本期契约建议，非强制 L3 代码）：
- 按 `substeps` 组织实现顺序、把 `acceptance_focus` 当成自检清单；
- 保持 `writable_paths` 内写入；不删不改 `cross_module_links.symbols` 指向的契约符号与跨模块接口，直至相关 XINTEG 检查点通过；
- 涉及 `arbitration` 的边界条件必须自测；
- 有 `quality_directives` 的任务按对应档位裁剪非核心内容，但保留契约/接口/加载安全与核心链路；
- 本组相关 `xintegr_targets` 的 `checks` 在各组自检/联调时执行。

### 7.3 `delivery_directive`（`delivery-directive/v1`）——"检验、合流、入库交给执行层"的契约

E1 顶层新增 `delivery_directive`（`orchestrator/delegation_contract.py`）。核心字段：

```jsonc
{
  "schema_version": "delivery-directive/v1",
  "group_id": "G-...", "group_kind": "production",
  "spec_version": "v1.0.0", "spec_commit": "<head_commit>",
  "mode": "delegated",                       // delegated | legacy
  "module_ids": ["M01"], "task_ids": ["SYS-001","SYS-002"],
  "delegation": {
    "owner": "execution_layer",
    "capabilities_required": ["self_verify", "merge_to_target_branch", "commit", "merge_audit_receipt"], // 实际常量列表见代码
    "capabilities_legacy": [...],
    "posture": "执行层自检、合入目标分支并提交；L2 审计 merge_audit_receipt（绑定+证据摘要+Git 真值），合法则跳过重建/合并；无回执时按 l2_keeps_e8_gate 回退旧 E8 或拒绝",
    "l2_keeps_e8_gate": true,
    "fallback_without_receipt": "run L2 legacy E8 gate"   // 或 "reject delivery (DELEGATED_RECEIPT_REQUIRED)"
  },
  "responsibilities": {
    "self_check": {"required": true, "must_run": ["task-level L1 / build / smoke on the candidate tree", "each task's acceptance_focus", "quality directives of the tasks in this group"], "must_report": ["checks[*].name", "checks[*].status", "checks[*].evidence_ref"], "failure_policy": "do not deliver a red candidate; report REWORK_NEEDED with failed checks"},
    "merge": {"required": true, "target_branch": "main", "integration_base": "<spec_commit>", "strategy": "fast-forward or merge commit from candidate tree; resolve conflicts inside the module write scopes only", "conflict_policy": "stop and report MERGE_CONFLICT ...; never force-push", "must_not_merge": ["other groups' unfinished modules", "files outside task writable_paths"]},
    "commit": {"required": true, "author": "execution@local", "message_template": "[{spec_version}] {group_id}: {summary}", "must_include": ["group_id", "module_ids", "task_ids", "candidate_tree_sha", "verification_evidence_sha256"]},
    "receipt": {"required": true, "schema_version": "merge-audit-receipt/v1", "transport": "task_package_delivered payload additive fields `merge_audit_receipt` (object) and `verification_evidence` (object with the same checks list)", "fields": [...], "verification_summary_items": ["total","passed","failed","skipped","checks"], "checks_item_fields": ["name","status","evidence_ref"], "evidence_binding": "evidence_sha256 = sha256(canonical JSON of verification_evidence); checks must equal verification_summary.checks; every check status PASS; skipped==0", "git_ground_truth": "L2 verifies git_commit_sha exists..., git_tree_sha equals its tree, integration_base is an ancestor of it, commit reachable from target_branch", "on_missing_receipt": "L2 treats delivery as legacy candidate and keeps E8 gate"}
  },
  "coordination": {
    "cross_module_tasks": ["XINTEG-01"],
    "note": "跨模块联调检查点（XINTEG）按组列出；在检查点通过前保持 architecture_directive.cross_module_links 声明的接口稳定"
  },
  "compat": {
    "legacy_execution_layer": "execution_plane v2 忽略未知顶层键，继续返回候选产物，L2 保留 E8 独立验收/合并（安全回退）",
    "delegated_execution_layer": "期望 L3 v3 实现上述职责并返回 merge_audit_receipt"
  }
}
```

**回执 `merge-audit-receipt/v1`（执行层 → L2，`task_package_delivered` 负载上的可选附加字段）**

- `merge_audit_receipt` 必填字段（`REQUIRED_RECEIPT_FIELDS` 由 `delegation_contract.py` 定义）：`schema_version`、`group_id`、`spec_version`、`target_branch`、`integration_base`、`git_commit_sha`、`git_tree_sha`、`merged_by`、`merged_at`、`candidate_tree_sha`、`verification_evidence_sha256`、`verification_mode`、`verification_summary` 等（以 `REQUIRED_RECEIPT_FIELDS` 为准）；`verification_mode="delegated_receipt"`；`verification_summary={total,passed,failed,skipped,checks}`，`checks[*]={name,status,evidence_ref}`，**全部 PASS 且 skipped==0**。
- `verification_evidence`：与回执同一份 `checks` 列表的原始证据对象；`evidence_sha256 = sha256(canonical JSON(verification_evidence))` 必须等于回执的 `verification_evidence_sha256`，且 `verification_evidence.checks == verification_summary.checks`。
- **L2 收到后实际做什么（已实现，`engine.py`）**：
  1. 仅 `delegation.mode=="delegated"` 时识别 `merge_audit_receipt`；mock 交付带委托回执 → `DELEGATED_RECEIPT_INVALID`；回执非法/不匹配 → `TECH_REJECTED`（失败码 `DELEGATED_RECEIPT_INVALID`）。
  2. 无回执：若 `l2_keeps_e8_gate=true`（默认）→ 走旧 E8 独立验收/合并；若 `false` 且 `require_receipt=true` → `DELEGATED_RECEIPT_REQUIRED` 拒绝。
  3. 合法回执：`_delegated_receipt_from_delivery` 做绑定校验（group、spec、candidate、commit/tree、证据摘要、全部 PASS），`_verify_delegated_git_ground_truth` 校验 Git 真值：`git_commit_sha` 存在于项目沙箱、其 tree 等于 `git_tree_sha`、`integration_base` 是其祖先、commit 可从 `target_branch` 到达。
  4. 通过后 `verification_mode="delegated_receipt"`，`verification_notes=["delegated_receipt_audited","l2_e8_build_and_merge_skipped"]`；L2 **不再运行 E8 的 build/smoke/merge/publish**，只复核 Git 真值并采用回执的 `git_commit_sha`；后续 `activate_milestone` 若见 `verification_mode=="delegated_receipt"` 只再核 Git 真值。
  5. 因此执行层必须**真的**已经 commit 到目标分支/合入（commit 可到达 `target_branch`）；否则 L2 的 Git 真值校验会拒绝。L2 不再独立跑测试；防"橡皮图章"依赖执行层自检+证据摘要+Git 真值+（默认的 E8 兜底/未来独立 CI），本期不宣称零信任。

**这就是"检验、合流、入库交给执行层"在编排层侧的完整落地**：责任清单（做什么、跑什么检查、合到哪、怎么提交、回什么回执）+ 审计校验 + 跳过 E8 的路径。执行层需要实现"拿仓库/工作区、跑检查、合流、提交、发回执"——那部分属于 L3 改动，本期未做。

### 7.4 执行层还需要配合上报的两类数据（为减重与联调闭环）

1. **时间压力报告**（E12 报告扩展字段或手动上报）：`available_hours`、`estimated_remaining_hours` 必填数值；`item_states`（`{task_id: "QUEUED"|"EXECUTING"|"SUBMITTED"|...}`）强烈建议必须上报，否则"未开工"只能按 L2 状态判断；`velocity`、`bottleneck_disciplines` 等可作为上下文记录。
2. **联调检查项执行结果**：XINTEG 是编排层检查点，真正联调测试需要执行层/CI 按 `xintegr_targets.checks` 执行，并把结果体现在自检证据/QA 中；编排层只根据触发任务状态置位并阻断 QA-FINAL。

### 7.5 本期 vs 下一阶段（给执行层的最小清单）

| 能力 | 本期（已提交） | 执行层下一阶段需要做 |
|---|---|---|
| 拿到微步骤/验收重点/减重指令 | ✅ 已在 E1 顶层与 `guidance_notes` 下发 | 读取并按档位执行 |
| 收到交付指令（自检/合流/入库/回执要求） | ✅ `delivery_directive` 下发 | 实现并遵守 |
| L2 跳过 E8 重建/合并 | ✅ 合法回执即可跳过 | 返回合法 `merge_audit_receipt` + `verification_evidence`，真的合入目标分支 |
| 强制"无回执即拒" | 配置开关 `l2_keeps_e8_gate: false`（默认 true 安全回退） | 在回执能力稳定后由人切换到 false |
| 执行层持有工作区/Git/锁/基线/回滚 | ❌ 未做（需改 `execution_plane/`） | 仓库模型、worktree、提交/回滚/标签、并发与写域隔离 |
| 独立验证/防橡皮图章 | 默认 L2 E8 兜底；回执审计 | 独立 CI/验证器或 L2 抽样复验（后续设计） |
| 任务级进度/velocity 遥测 | 减重侧接受 `item_states` 等字段；不新造 E12 遥测 | 上报 `item_states`、进度/预计完成/瓶颈 |
| 版本/CAS 统一 | 未改 `revision_seq` 协议 | 与 L2 协商单一版本源与 CAS |

---

## 8. 可视化：模块化架构视图

### 8.1 视图与信息层次

- **默认视图改为"架构视图"**（`data-dag-view="architecture"`，存在 `topology.architecture` 时）；无 architecture 数据的旧项目回退旧视图。旧"模块脉络/四阶段泳道"保留。
- **不做"策划方案→模块→小任务"三层树**；而是"多模块卡片 + 每模块内任务行 + 跨模块关系边 + 独立联调/仲裁区"的复合画布：
  - **顶部统计**：已完成模块 x/y、任务完成/总数、进行中、失败、联调节点 x/y、已减重任务数、待审批提案数。
  - **模块卡片**：标题、`module_id`、`gdd_ref`、pillar、优先级、core 标记、摘要、状态（DONE/ACTIVE/PARTIAL/PENDING/EMPTY）、进度条、`done/total`；模块内按计划顺序列任务（状态点、角色/kind、`quality_tier` 徽标、是否减重、微步骤/验收重点在详情）。
  - **跨模块关联（`cross_links`）**：SVG 曲线连接跨模块任务，按 `kind`（contract/arbitration/dependency）与状态（satisfied/pending/blocked/unknown）着色；hover/点击高亮关联模块与任务；详情面板列出符号、理由、两端状态。
  - **联调节点区（XINTEG）**：卡片/行显示标题、涉及模块、触发任务、涉及符号与检查项、状态（MISSING/PENDING/RUNNING/WAITING_VERIFY/WAITING_DECISION/SUCCEEDED/FAILED/BLOCKED）；无 TaskRecord 显示"未生成"。
  - **仲裁约束区**：参与者、约束、来源。
  - **减重区**：档位分布（Q3/Q2/Q1/Q0 计数）、已减重任务徽标、提案列表（状态/变更明细/待审批计数）；未做审批按钮。
  - **未归属区**：`TECH-001`、`INTEG-*`、`QA-FINAL`、`XINTEG`（旧数据/未入模块者）作为 `unassigned` 列表展示，不丢节点。
  - **兼容**：`legacy` 数据（无 architecture）仍渲染旧视图；`architecture` 中缺 TaskRecord 的 task_id 进 `missing_task_ids`，不崩。

### 8.2 数据契约（`topology.architecture`，`arch-view/v1`）

顶层：`schema_version`、`source`、`arch_schema_version`、`strategy_summary`、`project_id`、`spec_version`、`fallback_reason`、`risks[]`、`modules[]`、`unassigned[]`、`xintegr[]`、`cross_links[]`、`arbitration[]`、`tiers{}`、`descoping{}`、`stats{}`。

| 字段 | 结构/规则 |
|---|---|
| `modules[]` | `module_id,title,gdd_ref,pillar,priority,core,summary,state(DONE|ACTIVE|PARTIAL|PENDING|EMPTY),total,done,running,failed,progress_pct,task_ids[],tasks[],missing_task_ids[],group_id?`；`tasks[]` 为实时 TaskRecord 投影：`task_id,title,kind,role,priority,state(原始枚举),quality_tier,descoped,group_id,depends_on[],micro_steps[],is_xintegr:false,rationale?,substeps[],acceptance_focus[],estimate_hours?,...`；模块 state：无任务 EMPTY；全部完成 DONE；有在途 ACTIVE；有完成/失败/阻塞 PARTIAL；否则 PENDING（`running` 用 IN_FLIGHT：RUNNING/WAITING_VERIFY/WAITING_DECISION） |
| `unassigned[]` | 不在任何模块的真实节点（TECH-001、INTEG-*、QA-FINAL、XINTEG、旧项目全部任务），形状同任务节点 + `module_id:null` |
| `xintegr[]` | `node_id,title,module_ids[],trigger_task_ids[],state(MISSING|...|SUCCEEDED|...),status_zh,state_label,symbols[],checks[],rationale[],depends_on[],group_id`；无 TaskRecord → `MISSING`（"未生成"） |
| `cross_links[]` | `link_id,from_task,to_task,from_module,to_module,kind(contract|arbitration|dependency),symbols[],rationale,hard,status(satisfied|pending|blocked|unknown),status_zh,from_state,to_state`；状态：两端 SUCCEEDED → satisfied；任一端 FAILED/BLOCKED → blocked；from SUCCEEDED 且 to 在途/等待 → pending；缺端点/不可判定 → unknown；`hard` 缺省时仅 `dependency` 为 True |
| `arbitration[]` | `participants[],module_ids[],constraint,source` |
| `tiers` | `{Q3:{tier,label,count,task_ids[]},Q2,Q1,Q0}`，对全部模块+未归属任务重算；label：Q3 完整交付、Q2 轻度减重、Q1 大幅减重、Q0 延后/裁剪 |
| `descoping` | `schema_version,active(bool),descoped_count,pending_count,proposals[],summary{},tiers{task_id:{tier,from,authorization,hours_factor}}`；proposal 原始字段 + `status(pending|approved|rejected)` + `status_zh` + `change_count` + `task_ids[]` + `changes[]`；approved 提案在 tier 表缺失时回填 |
| `stats` | 仅模块内任务：`modules_total,done,active,partial,pending,empty,tasks_total,tasks_done,tasks_running,tasks_failed,xintegr_total,xintegr_done,descoped_tasks,unassigned_total,missing_tasks,cross_link_count,arbitration_count` |

> 口径提示：前端顶栏"任务 x/y"= 模块任务 + unassigned 全部任务（真实样例 7/12）；后端 `stats.tasks_total` 仅模块内（样例 8）。两者有意不同，报告/前端说明中需保持解释一致。

### 8.3 前端实现位置（文件名/符号）

- `frontend/index.html`：视图切换新增 `data-dag-view="architecture"`，默认选中。
- `frontend/app.js`：`normalizeArchitecture`、`buildArchitectureHtml`、`buildArchitectureEdgesSvg`、`renderArchitecture`、`bindArchitectureEvents`、`resetArchViewState` 等；`topologyMeta = data.architecture`；无该字段回退旧视图。
- `frontend/styles.css`：`.arch-*` 样式（模块卡片、状态/质量徽标、跨模块边、XINTEG 卡、详情面板、兼容节点）。
- 服务端路由：`GET /api/projects/<pid>/topology` 新增 `architecture`；`GET /api/projects/<pid>/architecture` 返回原始 plan/meta。

### 8.4 验证与已知缺口

- 后端：`tests/test_viz_topology.py::TestArchitectureTopology` 8 项全过（旧调用无 `architecture` 键、基本形状、状态投影、XINTEG 缺失容错、descoping 投影与档位徽标、malformed 容错、边状态、tiers/stats、不修改输入/session、无禁止 import、前端测试调用）；整个 `tests.test_viz_topology` 14 项通过（2 项 skip 为既有 fixture 缺失）。
- 前端：`node tests/test_arch_viz_frontend.mjs` → `arch_viz_frontend_ok (447 checks)`（v6 阶段结果；v6.1 已增至 **592 checks**，见 §11.2/§14.7）；旧 `tests/viz_topology_frontend.test.mjs` 用旧 payload 回归通过。
- 真实 HTTP + headless Chrome 验证：用临时 state 副本与临时 yaml 起真实服务，`GET /api/projects/xiyou-nverguo/topology` 返回 16 键 `architecture`（M01/M02 DONE、M03 ACTIVE 0/2、M04 EMPTY；unassigned 4；XINTEG 2 个 MISSING（旧 session 无 TaskRecord）；links 7 satisfied / 3 pending；tiers Q3 9/Q2 2/Q1 1/Q0 0；descoping active、descoped_count 3、pending_count 1），Chrome 渲染成功、**0 JS 错误**、状态栏与模块卡片/徽标正确。测试进程/Chrome/临时服务已停止；截图在 `%TEMP%\archviz\`（非交付物）。
- **缺口**：① 审批按钮未接前端（后端 API 可用）；② 真实样例中无 XINTEG TaskRecord（旧 session），XINTEG succeeded/running 渲染仅由 mock payload 覆盖；③ 实时刷新沿用旧页面机制；④ 旧 `tests/viz_topology_frontend.test.mjs` 依赖外部 payload，不能独立运行（既有情况）。
- **v6.1 更新（见 §14）**：旧项目不再回退旧视图，而是渲染只读回填 DAG（8 模块/39 任务/27 边）并给出只读横幅；真实 Chrome 实测独立页 67%、Studio 内嵌 85%（画布在上、详情在下）；模型中心含 DAG 架构师；同时修掉了"旧项目无架构数据→旧界面"和"iframe 隐藏首帧 auto-fit 失效"两个真实问题。上述缺口①仍存在，②仍存在（回填图 xintegr 为空，不虚构），④仍存在。

---

## 9. 兼容性与迁移

1. **配置**：
   - `dag_architect.mode: off`（代码默认）→ 不生成架构，旧行为（不编译架构、不建 XINTEG、不减重、E1 无新字段）。`orchestrator_runtime.yaml` 当前设为 `api`，用于本仓库真实运行；若网关/密钥不可用会自动回退确定性图，不会崩溃。
   - `descoping.enabled: false` → 不自动触发减重；手动 API 仍要求架构存在。
   - `delegation.mode: legacy` → 不下发委托指令、不审计回执（旧行为）；`delegated`（默认）且 `l2_keeps_e8_gate: true` → 安全过渡。
2. **旧项目/旧会话**（v6.1 更新）：`architecture_plan.json` 不存在且任务存在 → 执行路径 `get_architecture` 仍返回 `enabled:false`（不参与 E1/减重/派单）；可视化 `/topology` 返回**只读回填** `architecture`（`source="legacy_backfill"`, `backfill=true`, `executable=false`, `backfill_mode="visual_only"`）与 `planning` 兄弟键，前端显示只读横幅而非旧视图；仅当 `dag_architect.mode=off` 且项目无任何任务时，前端才回退旧拓扑。`request_descoping`/`decide_descoping` 在无真实架构时仍返回 `ERR_ARCH_DISABLED`（回填图不能触发减重）；E1 无新字段；E8 旧路径不变。旧项目不会被自动重跑 LLM 重画，也不会被回填改写任务（§14.2/§14.6）。
3. **旧模板**：`e1_planner` 保留 v1/v2 模板逻辑（`_auto_full_groups`/`_configured_groups`），旧 `test_orchestrator_v1`、`test_e8_*`、`test_execution_remote` 等通过。
4. **TaskRecord 字段**：未改 `se_contracts/schemas.py`；新信息放在既有字段 `depends_on`、`guidance_notes` 或 L2 私有 sidecar/状态文件里；`XINTEG` 用既有 `TaskKind.INTEG` 表示，不新增枚举。
5. **事件**：只新增事件类型（`ARCHITECTURE_PLANNED`、`XINTEG_VERIFIED`、`DESCOPING_PLANNED/APPROVED/REJECTED`）；旧事件不变。
6. **回滚**：把 `dag_architect.mode` 改回 `off` 并恢复旧配置即可关闭 v6 编排行为（已生成的 sidecar 不影响旧路径）；委托回执路径可通过 `delegation.mode: legacy` 关闭；代码回滚即 `git revert` 本提交。
7. **旧测试**：40 个测试模块全量运行，除时序用例单次抖动外全部通过（§11）。

---

## 10. 后果、风险与对策总表

| # | 这样做会有什么后果 | 已给出的解决方案 | 残余风险 / 边界 |
|---|---|---|---|
| R1 | LLM 生成不可靠：幻觉任务/符号、漏任务、成环、JSON 截断、非确定、慢/贵 | 只允许重排+关联；白名单符号；服务端全量校验；2 轮修复；确定性回退；`plan_hash`/`meta` 审计；`timeout 120s`、`max_tokens 6144`、`max_attempts 1`；可 `mode=deterministic/off` 关闭；事件/sidecar 可见 `fallback_reason` | 回退图粒度较粗；超大项目可能回退；LLM 非确定性仍存（温度 0.2 非 0）；真实调用需网关/密钥；一次建图最坏 3 次调用 |
| R2 | 模块细分多、任务微步骤多、E1 包/前端数据变大 | 模块数下界、单模块任务上限、微步骤 2~4 条、仅本组切片下发指令；前端模块卡片折叠/摘要 + 详情按需；`xintegr` 仅跨模块 pair 才生成 | 极大项目（几十模块）时 LLM 输出可能超 `max_tokens` → 回退；前端节点很多时性能未压测 |
| R3 | 跨模块硬依赖会经 E1 组级提升把两个模块串行，抵减并行/减重空间 | 提示词"硬依赖克制"；软质量检查；校验环；默认只有 `TECH-001` 硬前置，跨模块用 XINTEG+软边；计划/架构视图可看见硬边；人工可调 | 语义上确实硬的跨模块依赖仍会串行；未做"任务级派单绕过组级提升"（需动 L3） |
| R4 | 契约/仲裁边不进 CPM → 消费者可能不等生产者就并行开工；看似"模块已关联"但实际没被调度约束 | XINTEG 任务级触发 + 阻断 QA-FINAL；E1 下发 `cross_module_links`/`xintegr_targets`/`arbitration`；前端边状态可见；LLM 可把真实硬前置写成硬依赖 | 若 LLM 误把硬依赖当软边，并行时可能出现短暂接口不一致，靠 XINTEG/QA 兜住；联调检查项需要执行层真的跑 |
| R5 | XINTEG 只是"纸面检查点"：触发任务提交即置 SUCCEEDED，不代表真的做了联调测试 | 在 `checks/rationale/symbols` 中明确联调内容随 E1 下发；QA-FINAL 必须等所有 XINTEG；文档/报告如实说明；默认保留 L2 E8 独立验收（QA-FINAL 仍跑 L1/build/smoke/L2 QA） | **最大残余**：没有自动执行跨模块集成测试；执行层不执行 checks 时 XINTEG 仍会"变绿"。后续需由执行层/CI 真实验证或 L2 抽样复验 |
| R6 | "只验回执"防不了橡皮图章：执行层可伪造自洽证据；签名只是传输 HMAC | 回执多重绑定 + 证据摘要 + 全部 PASS + Git 真值（commit/tree/祖先/可达）；非法直接 `TECH_REJECTED`；**默认 `l2_keeps_e8_gate: true` 保留 L2 E8 独立验收**；本期不声称零信任 | 真回执一旦被接受，L2 不再复跑测试；无独立密钥/外部验证器/抽样复验；执行层自检仍可能漏检；建议在信任建立前保持 E8 兜底 |
| R7 | 减重依赖静态 CPM 与执行层自报；实际不一定省时；可能降低质量、伤及核心体验 | 按重算后关键路径收益选；只降未开工；P0/TECH/INTEG/QA-FINAL/XINTEG 硬保护；core 保底 Q2；配额 ≤35%/Q0 ≤10%；P1 与 Q0 人工；逐档 + 步数上限；缺口无法填平→`awaiting_approval/cannot_meet` | 估算误差；执行层可能报慢换减重（无独立交叉校验）；旧 L3 不读 `quality_directives` 时质量可能不随档位变化；Q0 是降质占位≠真正延后；Q0 依赖人工审批 |
| R8 | 不改 L3 时，减重/新指令对旧执行层只是"附加数据"；"检验/合流/入库全交执行层"未真正完成 | 契约 + 回执校验 + 跳过 E8 路径已实现；`delivery_directive` 明确职责；下一阶段清单明确（工作区/Git 模型、回执实现、强制模式）；旧 L3 忽略未知字段仍可跑 | 要真正"全交"必须改 `execution_plane/`（仓库/工作区/锁/提交/回滚/标签/权限）并另立评审与测试；本期未做，不能宣称已完成 |
| R9 | 旧数据/旧模板/旧测试被破坏；前端旧视图不可用 | 拓扑追加字段不改旧字段；E1 新字段仅架构启用时加；e1_planner 保留旧模板；旧测试全量回归；无 architecture 回退旧视图；v6.0 未改 `se_contracts`/`execution_plane`；v6.3 对 `execution_plane` 的改动限于返工选择性重置与 AI 退避（见 §16） | 旧项目看不到新架构视图（预期）；旧 session 无 XINTEG TaskRecord 时显示"未生成" |
| R10 | 回执路径/减重状态文件异常、并发写 | 回执校验失败→`TECH_REJECTED`，缺回执→E8 回退/拒绝；减重状态原子写；纯函数规划 + 审批幂等/复用提案；`invalid_report` 不改状态；测试覆盖 | 多审批人并发无 CAS；状态文件损坏→按空状态处理（`empty_state`），会丢历史档位（已有审计事件但不重建状态） |
| R11 | 可视化误导（把 XINTEG 绿当"联调通过"、把 MISSING 当失败、口径不一致） | 状态文案用 `status_zh`（如"未生成"）；`MISSING` 单独态；报告明确口径；无数据不虚构；前端零 JS 错误验证 | 用户可能仍把 XINTEG SUCCEEDED 理解为"联调测试通过"；需在 UI 文案/流程中持续说明其为检查点 |

---

## 11. 测试与验证

### 11.1 全量回归

命令：

```powershell
$env:PYTHONIOENCODING='utf-8'
$env:PATH="$env:USERPROFILE\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin;$env:PATH"
python -m unittest discover -s tests -p "test_*.py" -v
```

结果（`.team/full_test_run.log`）：`Ran 427 tests in 914.179s` → **426 passed, 6 skipped, 1 failed**。

- 唯一失败：`tests.test_l1_robustness.TestL1Robustness.test_sup12_step3_does_not_block_settings_during_llm`：`AssertionError: 2.9887736000237055 not less than 1.5 : step3 长任务期间设置接口被阻塞 2.99s`。它是**时序敏感断言**（要求设置接口 1.5s 内返回），当时全量套件与本地真实 LLM 调用（另一个后台进程）并发运行，机器负载高；单独重跑该用例：`Ran 1 test ... OK`。该测试路径（`update_agent_settings` / `step3_run_tree_fill`）本次未修改；判定为环境时序抖动，非本次回归。建议 CI 上串行执行或在低负载机器复跑确认。
- 6 项 skip 均为既有 fixture 缺失（`proj-cc59fe` handoff、QA-FINAL sample report 等）。
- 其余 426 项（含全部 v6 新测试、旧 `test_orchestrator_v1`、`test_e8_*`、`test_execution_*`、`test_mock_e2e_flow`、`test_viz_topology` 等）全部通过。

**v6.1 全量回归（最终结果）**：

- 命令同上；日志 `.team/full_test_v61b.log`：`Ran 471 tests in 553.435s` → **`OK (skipped=6)`**，即 465 passed / 6 skipped / 0 failed。
- 首轮 v6.1 全量（`.team/full_test_v61.log`，`Ran 471 tests in 652.845s`）出现 1 个失败：`tests/test_v6_architecture.py:532 LegacyWithoutArchitectureTests.test_legacy_mode_is_unchanged` 的 `assertFalse(arch["enabled"])`。原因是 v6.1 对旧项目返回只读回填（`enabled=True` 以便前端展示，但 `executable=False`、`backfill=True`），旧断言已过时；执行路径 `_get_architecture` 仍为 `None`。已把该测试改为 `test_legacy_execution_unchanged_and_display_backfill_is_readonly`，显式断言 `enabled=True` / `executable=False` / `backfill_mode="visual_only"` / `_get_architecture(pid) is None` / 减重仍 `ERR_ARCH_DISABLED`，随后重跑全量全绿。旧失败记录保留在报告与 `.team/` 日志中，便于复核。
- 前端逻辑测试 `node tests/test_arch_viz_frontend.mjs`：**592 checks OK**（v6 最初为 447 checks；v6.1 增加 planning 状态机、只读回填横幅、Studio 缩放/DAG 架构师行等断言）。

### 11.2 新增测试覆盖

| 测试 | 覆盖 |
|---|---|
| `tests/test_v6_architecture.py`（20 项） | 确定性架构/模块/微步骤；LLM 路径 mock（合法输出采纳、坏输出修复、修复失败回退、超时/缺 key 回退）；校验拒绝（未知任务/漏任务/非法符号/成环/坏结构）；编译（depends_on 重写、`guidance_notes`、XINTEG 任务、QA-FINAL 依赖、模块级/任务级无环、写域保留）；E1 v3 分组/组级依赖/旧模板兼容；`build_execution_plan` 接受含 XINTEG 的 session；真实 bundle（`handoff/proj-546523/v1.0.0`）确定性建图 + 编译 + E1 计划 + CPM；`get_architecture` 对旧项目返回只读回填但执行路径不变 |
| `tests/test_engine_descoping_flow.py`（4 项） | engine 真实接线：初始化带架构 → sidecar；`request_descoping`（within_budget/awaiting_approval/cannot_meet）；审批（approve/reject）后 CPM/档位/事件；`_maybe_auto_descope_locked` 由 E12 报告触发；状态文件落盘/重载 |
| `tests/test_descoping.py`（单独运行 42 项 OK） | 授权矩阵/保护/配额/步数/Q0 可达性/档位系数/CPM 覆盖/关键路径转移/approve部分批准/reject/幂等/superseded/invalid_report/缺字段/`quality_directives` schema/纯函数不改 session 等 |
| `tests/test_delegation_contract.py`（12 项） | 指令 schema/字段/模式/`l2_keeps_e8_gate`；回执校验（缺字段、错绑定、证据摘要不符、非全 PASS、skipped>0、schema 版本）；`normalize_delegation_config` 默认值 |
| `tests/test_viz_topology.py` 追加 8 项 | 见 §8.4 |
| `tests/test_architecture_ui_and_model_roles.py`（9 项，v6.1 新增） | 旧项目只读回填（不改执行数据、POST 幂等）、`/architecture`/`/architecture/plan`/`planning`/`architect-model` HTTP 路由、`CompositeOrchestratorRegistry` 两槽（QA + DAG 架构师）独立热更新、模型库角色含 DAG 架构师 |
| `tests/test_arch_viz_frontend.mjs`（Node，592 checks） | 架构视图 DOM/边/徽标/状态/tiers/descoping/XINTEG 容错/旧数据回退/事件绑定；v6.1 增加 planning 状态机（自动触发/轮询/重试）、只读回填横幅、DAG 架构师行与 Studio 缩放/Studio 布局断言等 |

### 11.3 真实调用与端到端冒烟

- **真实 LLM 建图（实测）**：使用真实 handoff `handoff/proj-546523/v1.0.0`（39 条基线任务），配置 `mode=api`、`model=auto/glm-5.4`、`api_base=http://127.0.0.1:3425/v1`、`timeout_sec=240`，脚本 `.team/live_arch_check.py`（日志 `.team/live_arch_check.log`、结果 `.team/live_arch_check_result.json`，均不提交）。
  - 结果：`source=deterministic_fallback`、`elapsed_sec=487.6`、`attempts=3`、`repaired=false`、`usage.calls=0`；`fallback_reason="llm_validation_failed: E_LLM_CALL: 第 3 轮模型调用失败: TimeoutError: timed out"`；`errors=["E_LLM_CALL: 第 1 轮模型调用失败: HTTPError: HTTP Error 502: Bad Gateway", "E_LLM_CALL: 第 2 轮模型调用失败: TimeoutError: timed out", "E_LLM_CALL: 第 3 轮模型调用失败: TimeoutError: timed out"]`。
  - 回退产物（确定性基线）：15 个模块（6 个 GDD 按职责切成 15 个模块，如 `M01 系统机制｜单屏三键输入与五回合守夜主循环`、`M02 叙事与场景逻辑｜…`、`M03 美术表现｜…`、`M04 音频表现｜…`）、31 个生产任务、80 条 `cross_links`、15 条 `arbitration`、48 个 `XINTEG`、每任务 4 条微步骤；`plan_hash=461eb458…`。这证明回退链路在真实 bundle 上工作，也说明默认 `max_repair_rounds=2` 在网关挂起时会等待 `(1+2)×超时`。
  - 之后探活：`GET http://127.0.0.1:3425/v1/models` 返回 20 个模型 id；对 `auto/deepseek-v4.1-flash`、`auto/glm-5.4`、`workbuddy/glm-5.4`、`auto/deepseek-v4-pro` 的极小 chat（`max_tokens=16`，45s 超时）全部超时；`curl -m 25` 得到 `http_code=000`、无响应。结论：**本地 magpie 网关当时不可用，真实模型建图的端到端结果本环境无法验证**；LLM 路径的正确性由 `tests/test_v6_architecture.py` 的 fake client 覆盖（合法输出采纳、粗略输出修复、软质量拒绝、超时/异常回退、传输错误快速回退）。
  - **据此的改进**：`plan_architecture` 现在遇到传输类错误（`E_LLM_CALL`：HTTP/超时/空响应）立即 `break` 回退确定性基线，不再把修复轮次浪费在重试不可达网关上；`fallback_reason` 前缀为 `llm_call_failed:`；单轮内重试仍由 `max_attempts` 控制。新增回归测试 `test_llm_transport_error_does_not_burn_repair_rounds`（`max_repair_rounds=3` 下仅调用 1 次、`attempts=1`、`llm_call_failed`），`tests.test_v6_architecture` + `tests.test_engine_descoping_flow` 共 23 项 OK。修复后真实网关挂起的最坏等待 ≈ `max_attempts × timeout_sec`（yaml 为 120s），而不是 3 倍。**修复后的真实网关联通性复测未再做**（网关始终无响应）。
- **v6.1 真实网关复测（2026-12-17 约 18:00，结果如实记录）**：
  - 网关已恢复可达：`POST http://127.0.0.1:3425/v1/chat/completions`（`auto/glm-5.4`、`max_tokens=8`）HTTP 200；`POST /orchestrator/api/settings/architect-model/test` 返回 `{"ok":true,"mode":"api","provider":"magpie","model":"auto/glm-5.4","latency_sec":5.7005,"reply":"{\"ping\": \"ok\"}"}`。模型中心显示 DAG 架构师"运行中：magpie · auto/glm-5.4"。
  - 但**真实 LLM 一次性建图未成功**：用真实 handoff（39 基线任务）重跑 `.team/live_arch_check.py`，`auto/glm-5.4`（`timeout_sec=240` 被 `clamp_http_timeout` 钳到 180s、`max_tokens=6144`）→ `elapsed_sec=180.2`、`attempts=1`、`usage.calls=0`、`source=deterministic_fallback`、`fallback_reason="llm_call_failed: E_LLM_CALL: 第 1 轮模型调用失败: TimeoutError: timed out"`；换 `auto/deepseek-v4.1-flash`、`max_tokens=16384` 同样 180.1s 超时。两次均回退确定性基线（15 模块 / 31 任务 / 80 cross_links / 15 arbitration / 48 XINTEG / 每任务 4 微步骤，`plan_hash=bdb7cf74…`）。
  - 用探针脚本定位原因：prompt 共 45,856 字符（约 24.4k tokens，flash 实测 `prompt_tokens=24435`）。小输出（`max_tokens=64/1024`）flash 4.4s/6.2s 正常返回；`max_tokens=2048`、`4096`、`6144`（均无 response_format）在 80–110s 内超时；带 `response_format` + 6144 在 170s 超时；glm-5.4 同样 180s 超时。**结论：当前本地网关对较长输出（≥2048 tokens）会挂起/超时，而完整架构 JSON（31 任务×微步骤 + 80 关联 + 48 XINTEG）远超该规模；因此真实 LLM 建图在本机仍不可用，当前新项目实际都会落到确定性回退图。** 这是环境/网关层面的限制（`se_llm/http_client.py` 超时上限 180s），不是校验回退逻辑故障；LLM 路径正确性仍由 fake client 单测覆盖，真实 LLM 生成质量尚无实测。
  - **后续改进（未本期实现）**：把建图拆成"先生成模块/任务骨架（≤1k tokens）→ 再分模块生成微步骤与关联 → 最后生成 XINTEG/仲裁"的分阶段调用，每阶段独立校验/合并/缓存，降低单次输出长度；或修复/更换支持长输出的网关。当前默认仍保留 `dag_architect.mode=api`（网关恢复长输出后自动生效）、失败立即回退确定性基线。
- **引擎级冒烟**：不依赖外网地跑通"建项目（deterministic 架构）→ E1 派单 → 交付回传 → E8/委托回执路径 → XINTEG 激活 → QA-FINAL"由测试覆盖（`test_v6_architecture`、`test_engine_descoping_flow`、既有 mock e2e 回归）；真实 LLM 仅用于建图验证。
- **前端真机**：见 §8.4（HTTP + Headless Chrome，零 JS 错误）。

### 11.4 未验证/需注意

- 真实 L3（含模型调用）端到端跑一整局不在本次自动化测试内（环境无 `MAGPIE_API_KEY` 的完整游戏执行条件）；未修改 `execution_plane`，旧 E1 兼容性由契约/测试与 mock 验证。
- 前端的审批按钮未做；真实含 XINTEG 记录的样例只在 mock 中验证。
- 时序用例在 CI 高负载下可能再次抖动，建议单列或放宽阈值（本次未改旧测试阈值）。
- **真实 LLM 建图尚未端到端成功**（见 §11.3 v6.1 复测）：网关可达但长输出超时，新项目当前实际使用确定性回退 15 模块 DAG；旧项目为只读回填 8 模块 DAG。界面与执行链路均已验证，但"由大模型真正画出并采用"这一步需分阶段生成或更换网关后再验收。

---

## 12. 后续路线（不是本期已完成项）

1. **执行层接管检验/合流/入库（需改 `execution_plane/` 与可能的共享契约）**：
   - L3 获得持久仓库/工作区（clone/基线 `spec_commit`、worktree、锁、写域隔离、提交/回滚/标签、并发合流策略）；
   - L3 实现 `delivery_directive`：自检（L1/build/smoke + acceptance_focus + quality_directives）→ 合入 `target_branch` → commit → `task_package_delivered` 携带 `merge_audit_receipt` + `verification_evidence`；
   - 将 `l2_keeps_e8_gate` 切到 `false`；L2 侧 `publish_e8_package`/E8 的 main 写入点按迁移矩阵逐步退出（G1/G2/Delta/QA/tag 的 L2 写入点也要列清）；
   - 信任模型：独立 CI/验证器或 L2 抽样复验；密钥/签名设计；回执失败/冲突/回滚补偿。
2. **版本与状态统一**：`revision_seq` 双计数器、L3 `_replan`、CAS、减重/重规划后的版本与派单一致性；E12 任务级遥测（`item_states`、velocity、ETA、瓶颈）；减重与 claim 的竞态控制（L2 下发档位到 L3 的确认/版本）。
3. **XINTEG 真实验证**：执行层/CI 按 `checks` 执行联调并把结果回执；或在 L2 侧增加抽样复验；明确"XINTEG SUCCEEDED"只表示触发任务完成，不是联调测试通过。
4. **审批 UI 与审计**：前端接入 `/descoping/decide`；减重提案接受/拒绝/部分批准；审批记录、操作者、时间；LLM 建图预览/人工确认（G1 或独立入口）；原始 LLM 响应与修复历史落盘（审计）。
5. **减重反欺诈与校准**：用 Git 提交时间/任务 claim 记录/历史 actual runtime 交叉校验 `available_hours`/`estimated_remaining_hours`；velocity 平滑与冷启动；关键路径转移/收敛性测试扩展。
6. **Delta/REVOKE_SPEC 与重画 DAG**：升版时重建/增量刷新架构、旧图冻结与在途任务继承、指纹失效策略；`referenced_by` 覆盖不足的告警/人工补录。
7. **可视化增强**：审批按钮、XINTEG 真实验证结果、边筛选/聚焦/折叠、时间水位/工期、减重前后对比；大数据量性能。

---

## 13. 交付物与分支

- 分支：`new-SE`（基于 `main` @ `3fc28ae` 的工作树；**不合并 main，不合并其他分支**）。
- 主要代码：见 §3.3；本报告：`docs/v6_modular_orchestration_design.md`。
- v6.1 追补（§14）新增：`orchestrator/architecture_backfill.py`、`orchestrator/architect_registry.py`、`tests/test_architecture_ui_and_model_roles.py`、`docs/assets/v6.1/` 现场截图；其余修改见 §3.3 "v6.1 修改"。
- 不随提交：`.team/`（评审、侦察、测试日志等内部工作产物）、`汇报材料/`（既有未跟踪目录，不属于本次改动）。
- 提交方式：仅提交本次相关文件到 `new-SE` 并推送到 `origin/new-SE`；推送后确认远程分支与本地一致、`main` 未变。

---

## 附录 A：给执行层的"一页纸"（可直接贴在派单说明里）

1. 你收到的是 E1 事件（`group_dispatched`）：原有字段照旧；多了 `architecture_directive`（本组模块/任务/微步骤/验收重点/跨模块链接/仲裁/XINTEG 目标）、`quality_directives`（本组减重任务的质量档位与要求）、`delivery_directive`（自检/合流/提交/回执责任）、`capabilities`。
2. 按 `substeps` 实现、按 `acceptance_focus` 自检；遵守 `architecture_directive.cross_module_links` 声明的接口与符号，在相关 `xintegr_targets` 检查点前保持稳定。
3. 有 `quality_directives` 的任务按档位裁剪：Q2 轻度、Q1 大幅但保留契约/接口/加载安全、Q0 最小占位且不删契约符号；不要越出 `writable_paths`。
4. 若具备委托能力：自检（L1/build/smoke + 验收重点 + 质量指令）→ 合入 `target_branch`（基线与冲突按指令）→ commit → 回传 `task_package_delivered` 时带 `merge_audit_receipt` + `verification_evidence`（全部 PASS、skipped=0、证据摘要一致）。L2 校验通过就跳过 E8 重建/合并；不合法会被拒；未带则按配置回退旧 E8 或拒绝。
5. 时间不够时，尽早回传报告：`available_hours`、`estimated_remaining_hours`、`item_states`（每个任务的 L3 状态），可带 `velocity`、瓶颈。编排层只会对 `QUEUED` 的未开工任务按授权减重（P2 自动、P1/Q0 人工），P0/核心底线/保护任务不会动；并会回发新的质量指令；不会删任务、不会替你跳过契约。

## 附录 B：关键文件与行号索引（便于复核）

| 主题 | 位置 |
|---|---|
| LLM 规划/校验/回退/指令 | `orchestrator/architecture_planner.py`（`build_arch_context`、`min_modules_for`、`deterministic_plan`、`validate_and_normalize`、`llm_quality_errors`、`plan_architecture`、`build_architecture_directive`、`normalize_arch_config`） |
| 架构编译 | `orchestrator/architecture_compiler.py`（`compile_architecture`、`_assert_group_acyclic`、`xintegr_node_ids`、`architecture_fingerprint`、`describe_execution_contract`） |
| 减重策略/算法/授权 | `orchestrator/descoping.py`（`DEFAULT_POLICY`、`_Planner`、`plan_descoping`、`approve_proposal`、`reject_proposal`、`duration_overrides`、`quality_directives`、`_pick_best`、`:1102-1192` 授权分类） |
| 委托契约 | `orchestrator/delegation_contract.py`（`normalize_delegation_config`、`build_delivery_directive`、`validate_merge_audit_receipt`、`evidence_sha256`、`REQUIRED_RECEIPT_FIELDS`） |
| 引擎接线 | `orchestrator/engine.py`（`:431-573` 架构/减重辅助与 XINTEG 激活；`:576-714` 减重 API；`:819-945` 委托回执提取/Git 校验；`:1126-1214` 初始化；`:1886-1927` E1 顶层新增字段；`:2282-2320` 回执识别；`:2502-2555` delegated 跳过发布/XINTEG 激活） |
| E1 分组 | `orchestrator/e1_planner.py`（v3 分组、组级依赖、`group_is_ready`、旧模板兼容） |
| CPM 覆盖 | `orchestrator/cpm.py`（`compute_cpm(..., duration_overrides=...)`） |
| 可视化投影 | `orchestrator/topology.py`（`_build_architecture_view`、`_build_descoping_projection`、`build_project_topology`） |
| 前端 | `frontend/app.js`（`normalizeArchitecture`、`buildArchitectureHtml`、`buildArchitectureEdgesSvg`、`renderArchitecture`）、`frontend/index.html`、`frontend/styles.css` |
| REST | `orchestrator/server.py`（`/architecture`、`/descoping`、`/descoping/decide`、`/topology`） |
| 配置 | `orchestrator_runtime.yaml`（`dag_architect`、`descoping`、`delegation`） |
| 测试 | `tests/test_v6_architecture.py`、`test_engine_descoping_flow.py`、`test_descoping.py`、`test_delegation_contract.py`、`test_viz_topology.py`、`test_arch_viz_frontend.mjs` |
| 评审原始记录（未提交） | `.team/report_review.md`、`.team/flow_map.md`、`.team/llm_scout.md`、`.team/viz_scout.md` |

---

## 14. v6.1 追补（2026-12-17 下午）：旧项目也能看到模块化 DAG，DAG 架构师进入模型中心

### 14.1 追问与根因

用户在 v6 首次提交（`2284b5d`，仅 `new-SE`）后追问：**"第二层可视化不是没改吗？DAG 图我为什么没看到？界面为何还是原样？模型分配里为何没有画 DAG 的 agent？"**

现场核查结论：**不是界面没改，而是用户当前打开的是旧项目，新视图根本没有被数据点亮**；同时模型中心确实漏了 DAG 架构师这个工种。三个具体原因：

| # | 现象 | 根因（代码级） | v6.1 修复 |
|---|---|---|---|
| 1 | 第二层制作排程还是原来的"模块脉络/四阶段泳道"，没有模块卡片 DAG | v6 的真实架构（`architecture_plan.json`）只在**新项目初始化** `_init_new_project` 时生成；旧项目 `proj-546523`（39 任务，31 运行中）等没有该文件；`/topology` 因此不带 `architecture` 键；`frontend/app.js` 在无 `architecture` 时回退旧视图 | `orchestrator/architecture_backfill.py`：对无真实架构的旧项目，从既有 handoff（`gdd_ref` 归属、任务标题/状态、`INTEG` 联调任务、`system_interaction_matrix`、既有依赖）**即时派生只读展示用架构**；`/topology` 永远带 `architecture`（真实 plan 或 `legacy_backfill`）；前端不再回退旧视图 |
| 2 | 旧项目没有"正在画图"的过渡/触发链路；真正要 LLM 重画也没有入口 | `get_architecture` 只读 sidecar，不负责补齐；`server.py` 没有 plan 触发/状态接口；前端只认 `topology.architecture` | 新增 `planning` 兄弟键（`missing/planning/ready/failed` + `backfill_mode/can_generate/architecture_enabled/...`）、幂等 `POST /api/projects/<pid>/architecture/plan`；前端 `archPlanState` 状态机：占位 → 自动触发一次 → 每 2.5s 轮询 → 超时/失败可重试；旧项目得到只读回填即 `ready`，不空转 |
| 3 | 模型分配（模型中心）里没有画 DAG 的 agent | 模型库只注册了 `orch::ROLE_QA_INTEG` 一个 L2 槽（`routing_by_layer["orchestrator"]` 长度 1）；画图模型只能由 `orchestrator_runtime.yaml` 的 `dag_architect` 写死，不在 UI 分配/热切换 | 模型库新增 `orch::ROLE_DAG_ARCHITECT`（显示名"DAG 架构师（模块化拆分与跨模块联调编排）"）；新增 `ArchitectModelRegistry` 读取 yaml 默认/模型库槽/覆盖并持久化；`/api/settings/architect-model` 可查看/修改/测试连通性；规划实际改用注册表选出的模型（支持 api / cli / mock）；模型中心 L2 组现显示 2 行（独立 QA 验收官 + DAG 架构师），总计 27 个 agent |

补充：Studio 内嵌的"制作排程"页把架构视图放在很窄的区域，旧 CSS 在窄屏用 51% 缩放、右侧详情面板把画布挤到约 520px，字号过小不易辨认；并且 iframe 首次渲染时还处于 `display:none`（宽度 0），auto-fit 计算只能回落到 100%，切回来后画布被裁切。v6.1 一并修复（§14.5）。

### 14.2 旧项目为什么用"只读回填"而不是直接让 LLM 重写

**决策：旧项目只读展示；真实 LLM 画图只面向新项目初始化，不自动重写正在运行的项目。** 理由：

1. **执行安全**：旧项目 `proj-546523` 已有 39 个任务、31 个运行中，E1 已派单、L3 正在按旧 `depends_on`/分组执行。若此刻用 LLM 产出的新架构覆盖并编译，会改写 TaskRecord 依赖、插入 XINTEG 任务、改变分组，可能使在途任务失配/重派/重复交付，超出"只改编排层和可视化"的安全边界。真实架构要接入执行链必须走"冻结在途 → 重规划 → 版本切换"的迁移流程（§12.6，后续工作）。
2. **LLM 网关现实**：本环境 magpie 网关在 v6 实测时 502/超时（§11.3），自动对旧项目触发真实 LLM 重画很可能只得到回退图并让用户长时间等待占位；同步等待也不适合 HTTP 读接口。
3. **可验证、快、确定性**：回填是纯函数式投影：任务仍按 `gdd_ref` 归到 8 个模块（`BOOTSTRAP`、`M01`~`M06`、`ACCEPTANCE`）；模块内就是真实任务（39/39 全部出现，不增不减）；跨模块边由既有依赖 + GDD 交互矩阵/INTEG 推导（27 条：15 条 `arbitration`、12 条 `dependency`）；状态/进度/完成数全部来自真实 `TaskRecord`；不写盘（`_get_architecture_display(persist=False)` 纯读；仅 `start_architecture_planning` 显式触发时缓存回填图）。

**只读回填的硬边界（代码保证）**：

- `architecture_backfill.build_backfill_architecture` 只读 `SessionState`/`HandoffBundle` 并返回 `ArchitecturePlanResult`（`source="legacy_backfill"`、`backfill=True`）；**不写 TaskRecord、不新增任务、不生成 XINTEG TaskRecord、不改 E1**。
- `topology` 投影显式带 `backfill: true`、`executable: false`、`backfill_mode: "visual_only"`、`source: "legacy_backfill"`；回填图复用 `arch-plan/v1` 信封并在 `plan` 内带 `backfill: true`、`source: "legacy_backfill"`（`meta.schema_version="arch-meta/v1"`），`topology.architecture.arch_schema_version` 仍为 `"arch-plan/v1"`；前端据 `backfill/backfill_mode/source` 显示"只读诊断视图"横幅（"旧项目在途：模块化 DAG 为只读诊断视图；模块/任务进度取自真实状态，联调检查点尚未接入执行链"）。
- 执行路径 `engine._get_architecture`、`build_architecture_directive`、`_maybe_auto_descope_locked`、`request_descoping` **只使用真实 `arch-plan/v1`**，回填图不会进入 E1、不参与减重（回填项目请求减重会得到"架构未启用"）；`xintegr` 在回填视图中为空（0/0，无 TaskRecord，不虚构联调通过）。
- 真实架构的优先级：一旦项目存在真实 `arch-plan/v1`（LLM 或确定性）且 `spec_version` 匹配，`_get_architecture_display` 直接返回真实 plan（`backfill=false`），回填不覆盖它；回填图在任务集合变化时会重建（`_backfill_plan_is_fresh`），不会展示过期任务。

### 14.3 给新项目的真实 LLM 画图与 `planning` 状态契约

- **真实 LLM 建图时机不变**：仅新项目初始化/导入（`_init_new_project`）按 `orchestrator_runtime.yaml` 的 `dag_architect`（默认 `api`，模型中心可热切换）调用 `plan_architecture`；失败按既有"校验修复 → 确定性回退"逻辑处理并记 `source/fallback_reason`。不会在旧会话上自动重跑，避免上述安全问题。
- **`GET /api/projects/<pid>/topology`** 新增兄弟键 `planning`（不放进 `architecture`，不破坏既有 `architecture` 形状）：
  - `status`: `missing | planning | ready | failed`；`planning`: bool；`architecture_enabled`: bool；`can_generate`: bool；`error`: string|null；`backfill_mode`: `"visual_only"`|null；`source`: `legacy_backfill | llm | deterministic_fallback | ...`；`fallback_reason`；`model`；`provider`；`mode`: `off | llm | fallback | backfill | ...`；`started_at`；`finished_at`。
  - 旧项目（任务存在、无真实 plan）→ `status="ready"`, `mode="backfill"`, `source="legacy_backfill"`, `backfill_mode="visual_only"`；有真实 plan → `ready`，带 `model/provider/mode`；无任务且规划器开启 → `failed` + 明确 error；规划器关闭且无 plan → `missing/can_generate=false`（前端回退旧拓扑，保持 `dag_architect.mode=off` 的旧行为）。
- **`POST /api/projects/<pid>/architecture/plan`**（body `{}` 或 `{"force": true}`）：幂等。有真实 plan 直接返回当前状态；旧项目有任务 → 同步回填并 `persist=True` 缓存；无任务 → `failed` 带原因；不重复触发并发规划。注意：该入口**不会**对旧项目调用真实 LLM；`force` 目前同样幂等返回现状（真实重规划属 §12.6 后续工作）。
- **`GET /api/projects/<pid>/architecture`** 仍返回原始 `{plan, meta}`（真实 plan 或只读回填），便于审计。
- **前端状态机**（`frontend/app.js`：`normalizePlanning`、`archPlanAfterRefresh`、`archPlanSyncTopology`、`archPlanCurrentUi`、`buildArchPlanNoticeHtml`、`archPlanPollTimer` 等）：`missing + can_generate` 自动 POST 一次并轮询（2.5s 间隔、上限约 90s，超时给重试按钮）；`planning` 显示"LLM 架构师正在分析策划案并绘制模块化 DAG…"占位；`failed` 显示错误与重试；`ready + backfill` 显示只读横幅；切换项目时旧轮询按 pid 代数失效；旧后端无 `planning` 键时静默回退旧视图（向后兼容）。

### 14.4 DAG 架构师进入模型中心（问题三的直接修复）

- **路由角色**：`model_library.py` 新增 `ROLE_DAG_ARCHITECT`（`key="orch::ROLE_DAG_ARCHITECT"`, `layer="orchestrator"`, 能力标签 `architect`/架构统筹），与 `ROLE_QA_INTEG` 并列，可各自独立选模型/被推荐；`routing_by_layer["orchestrator"]` 由 1 行变为 2 行（QA + DAG 架构师）；两者分槽独立、不强制互相异构（既有跨厂商异构检查针对 QA/生产工种，未改其判定口径）。模型中心（`studio_frontend/app.js` L2 组）显示"DAG 架构师（模块化拆分与跨模块联调编排）"，当前生效：`magpie · auto/glm-5.4`（yaml `dag_architect` 默认），并可从模型库任一可用模型（含 CLI）指定/恢复自动推荐；全中心 agent 数 15+2+10=27（原 26）。
- **`orchestrator/architect_registry.py`**：
  - `ArchitectModelRegistry`：读 yaml `dag_architect` 默认（mode api/cli/mock/off、provider、model、api_base、api_key_env、timeout_sec、max_attempts、max_tokens 等，带边界钳制）→ 读模型库 `orch::ROLE_DAG_ARCHITECT` 槽位 → 读持久化覆盖 `_architect_settings.json`（位于 L2 state root）；支持 `get_settings_snapshot`、`apply_settings`（改模型/恢复默认/启停/热更新）、`test_connection`、`force_mock`（测试/联调）、`get_arch_spec`/`get_arch_client`；规划时由 `plan_architecture` 使用其选出的 `effective` 模型与客户端。
  - `CompositeOrchestratorRegistry`：组合"独立 QA 槽 + DAG 架构师槽"，让既有 `OrchestratorModelRegistry` 的 QA 设置/测试接口保持原契约，同时把 `orch::ROLE_DAG_ARCHITECT` 纳入同一 L2 编排层注册表。
  - `CliArchitectClient`/`build_architect_client`：当选中的是本地 CLI（Claude/Codex/Gemini/AGY 等）时，经 `CliLlmClient.invoke("arch_plan", ...)` 适配为 planner 的 `call_json` 契约；API 模型走既有 `HttpLlmClient`。
- **REST**：`GET/POST /api/settings/architect-model`、`POST /api/settings/architect-model/test`（与既有 `qa-model` 设置接口分开，旧 QA 调用不受影响）；`/api/settings` 概览中 `routing_by_layer`/`all_routing` 已含 DAG 架构师行。
- **对执行层的影响**：**没有变化**。v6.1 不改 E1 字段、不改委托回执契约、不改减重策略；模型中心只是把"谁来画 DAG"从写死配置变成可视可配。新项目仍按 §7 的内容派给执行层；旧项目仍按原 E1（回填不参与）。

### 14.5 可视化可读性与自动适配修复

| 问题 | 修复 |
|---|---|
| Studio 内嵌（制作排程）中 DAG 画布仅约 520px 宽、默认缩到 51%，字号过小；右侧详情/概览占宽 | `frontend/styles.css` 末尾追加 `body.in-studio .arch-main{flex-direction:column}`、`body.in-studio .arch-detail-slot{width:100%;max-height:300px}`、`body.in-studio .arch-canvas-scroll{height:64vh}`：Studio 内改为**画布在上全宽、详情/概览在下**；独立页仍保持左右布局 |
| Studio iframe 首帧隐藏（宽度 0）导致 auto-fit 回落 100%，切回后被裁切；旧代码 `redrawActiveDagEdges` 对 architecture 直接 return，不修正缩放 | `renderArchitecture` 写入 innerHTML 后立即按 `archFitZoom()` 重新结算 auto-fit；`redrawActiveDagEdges` 的 architecture 分支在 `archViewState.autoFit` 时按当前容器宽度重算并 `archApplyZoom()`（`studio:shown` / resize 触发）；首次可见即正确适配 |
| 旧项目无数据时界面与旧版一模一样 | 不再静默回退：旧项目展示回填的 8 模块 DAG + 只读横幅；只有规划器关闭且无 plan/无任务时才回退旧拓扑 |

**实测（1600×1000，真实服务 + Headless Chrome，详见 §14.7）**：

- Studio（`http://127.0.0.1:8080/` → 制作排程 → 架构视图）：默认缩放 **85%**、三列可读、画布宽 856px；8 个模块卡片（`BOOTSTRAP` 已完成 1/1；`GDD-M01`~`M06` 进行中；`ACCEPTANCE` 未开始）、39 条任务行全部在模块卡片内、27 条跨模块边（15 仲裁 + 12 依赖）可见、只读横幅 1 条；顶部统计"已完成模块 1/8、任务 1/39、进行中 31、联调节点 0/0、已减重 0 个、规划来源 legacy_backfill"。
- 独立编排页（`/orchestrator/`）：默认缩放 **67%**（`world 1004×1260`），点击 `BOOTSTRAP` 模块卡片 → 详情显示"模块任务 1"与"跨模块关联 6"（XL-016~XL-021，dependency 待联调，硬约束，symbol 空，说明"基础工程前置：TECH-001 是 GDD-M01 模块内 12 个任务的共同前置依赖（聚合展示）"等）；`GDD-M01` 等模块点击同样可见模块任务与关联。
- 模型中心：27 个 agent（15 L1 + 2 L2 + 10 L3）；"DAG 架构师（模块化拆分与跨模块联调编排）"行显示"运行中：magpie · auto/glm-5.4"；模型切换/测试接口单测通过。
- 截图（随本次提交放在 `docs/assets/v6.1/`）：
  - ![Studio 内嵌架构视图（85%，旧项目只读回填，8 模块 / 39 任务 / 27 边）](assets/v6.1/01_studio_arch_view.png)
  - ![独立编排页架构视图（67%，模块卡片 + 跨模块边 + 只读横幅）](assets/v6.1/02_orchestrator_arch_view.png)
  - ![点击模块卡片后的详情（模块任务 1、跨模块关联 6）](assets/v6.1/03_module_detail.png)
  - ![模型中心 L2 编排与独立验收：独立 QA 验收官 + DAG 架构师（运行中 magpie · auto/glm-5.4）](assets/v6.1/04_model_center_dag_architect.png)
  - ![Studio 内嵌点击模块后的详情面板](assets/v6.1/05_studio_module_detail.png)

### 14.6 后果、残余风险与边界（v6.1 新增）

| # | 后果/风险 | 对策 | 残余 / 诚实边界 |
|---|---|---|---|
| V1 | 旧项目看到的 DAG 是"回填诊断图"而非 LLM 重画图；模块划分沿用任务 `gdd_ref`（粗于真实 LLM 语义细分），`GDD-M01`~`M06` 是"一个 GDD 模块"，不是 v6 新项目那种 15 个细粒度模块 | 横幅、`source`、`backfill_mode` 明确标只读；真实 LLM 细粒度建图用于新项目或后续冻结重规划；回填模块内任务仍是 13/4/4/6/4/6 个真实子任务，跨模块边 27 条可见 | 用户若期望旧项目也由 LLM 重新细分成 15 模块，本期**没做**（安全原因 + 网关不可用）；需按 §12.6 做"冻结在途 → 重规划 → 切版"后才能安全开启 |
| V2 | 回填图可能误导为"可执行架构/已联调" | `executable=false`、`backfill_mode=visual_only`、banner、xintegr 0/0 显示"未生成"、报告多处说明；执行路径只认真实 plan 有测试保证（`test_architecture_ui_and_model_roles`、`test_viz_topology`） | 屏幕空间有限，banner 文案较长；后续可加 tooltip 解释"如何为旧项目生成真实架构" |
| V3 | 回填图随任务变化重建；模块状态/边状态是投影，不等同于调度真值 | 状态直接读 `TaskRecord`；边状态由两端任务状态推导；任务集合变化触发重建 | 旧项目没有 XINTEG 记录，联调检查点无法显示；不补造 |
| V4 | DAG 架构师模型可被错误切换/网关挂起导致建图失败 | `ArchitectModelRegistry` 带边界钳制与连通性测试；`force_mock` 仅在测试/联调；规划失败仍回退确定性基线并保留 `fallback_reason`；`mode=off` 全关 | **v6.1 实测：网关已可达（模型中心显示运行中、`test_connection` 5.7s OK），但完整建图调用 180s 超时**（glm-5.4 与 deepseek-v4.1-flash 均失败；探针显示 ≥2048 tokens 输出即挂起，见 §11.3）。因此当前真实 LLM 画图尚未端到端成功，新项目实际使用确定性回退图（15 模块/31 任务/80 关联）；`test_connection` 只验证可达性，不代表输出满足 schema；需分阶段生成或修复网关后再验收 |
| V5 | 改 `model_library` 角色数影响旧测试/旧 UI 计数 | 已更新 `test_integrated_features`（orchestrator 1→2 并断言两个 key）、`test_model_library_and_fixes`、`test_studio_unified`、`test_viz_topology`；全量回归见 §14.7 | 外部若有脚本硬编码 26 个 agent/1 个 L2 槽需同步（仓内已查无遗漏） |
| V6 | Studio 内嵌与独立页布局不同，缩放/滚动行为不同 | CSS 作用域限定 `body.in-studio`；auto-fit 按容器实时计算；窄屏下 85% 仍可缩放/平移，三列可见、剩余列横向滚动 | 画布高度 64vh 在窗口很小（<700px 高）时显示任务行仍偏少，可手动缩放/滚动；未做虚拟滚动/大数据性能优化 |
| V7 | `start_architecture_planning` 对旧项目只做回填、`force` 不会触发 LLM 重画 | 文档/响应 `mode=backfill` 如实说明；真实重规划留到 §12.6 | 用户若在 UI 点"重新规划"不会重画旧项目：当前没有该按钮/入口（避免误触发），需后续提供"冻结重规划"专用流程 |

### 14.7 验证记录（v6.1）

- **自动化单测/接口测试**：见 §11.1 全量回归结果（v6.1 后重跑）。新增 `tests/test_architecture_ui_and_model_roles.py`（9 项）覆盖：回填只读（旧项目得到 visual_only 回填且不改执行数据、GET/POST 后任务不变）、`/architecture/plan` 幂等、拓扑/架构/planning/模型设置 HTTP 路由、`CompositeOrchestratorRegistry` 同时暴露两个 L2 槽、DAG 架构师设置热更新不影响 QA 槽（反之亦然）、模型库角色含 DAG 架构师；前端 planning 状态机（自动触发/轮询/超时重试/只读横幅/`backfill_mode` 渲染）与 Studio 模型中心 DAG 架构师行/计数由 `node tests/test_arch_viz_frontend.mjs`（592 checks，§9 planning 区段）与真实 Chrome 检查覆盖。
- **真实 HTTP + Headless Chrome 现场验证**（`.team/live_ui_check.mjs`，真实 `run_all.py`：studio 8080 + L2 8081 + L3 8082；Chrome CDP 9334 访问 Studio → 点"制作排程" → 检查 iframe DOM；再访问独立 `/orchestrator/` 点击模块；再开模型中心）：**21/21 checks PASS**（`unexpected errors=0`；4 条 `proj-25e762` 的既有 404 为 Studio 切层噪声，已列为 `knownPreexisting`，与本次无关）。快照 `.team/live_ui_report.json`：orchestrator source=`legacy_backfill`、8 模块、39 任务行、27 边、只读横幅、独立页 67%；Studio iframe 同样 8 模块/39 任务/27 边/横幅，85% + `mainDir=column` + `scrollerW=856`；模型中心 27 agents、L2 含"DAG 架构师"且显示 `运行中：magpie · auto/glm-5.4`。
- **全量回归（最终）**：`.team/full_test_v61b.log`：`Ran 471 tests in 553.435s` → **`OK (skipped=6)`**（465 passed / 0 failed）。首轮 v6.1 全量 `Ran 471 tests in 652.845s` 仅 1 失败：`test_v6_architecture.LegacyWithoutArchitectureTests.test_legacy_mode_is_unchanged` 的旧断言 `assertFalse(arch["enabled"])` 与只读回填语义冲突；已改为 `test_legacy_execution_unchanged_and_display_backfill_is_readonly` 并显式断言 `_get_architecture is None`、`executable=False`、`ERR_ARCH_DISABLED` 等，复跑全绿。`tests.test_l1_robustness` 单独复跑 12 项通过；`tests.test_integrated_features` 的旧断言已更新为 2 个 L2 槽（QA + DAG 架构师）。
- **真实 LLM 复测（未成功，如实记录）**：网关已可达（`test_connection` ok，5.7s；`auto/glm-5.4`、`auto/deepseek-v4.1-flash` 均试过），但完整建图调用 180s 超时（`source=deterministic_fallback`、`attempts=1`、`usage.calls=0`）；探针显示 prompt 约 24.4k tokens，输出 ≥2048 tokens 时网关挂起（1024 tokens 6.2s OK）。详见 §11.3。**结论：真实 LLM 画图端到端尚未成功，当前实际使用确定性回退图（15 模块/31 任务/80 关联/15 仲裁/48 XINTEG）**；旧项目为只读回填图（8 模块/39 任务/27 边）。
- **未验证/未做**：真实 LLM 网关的 v6.1 DAG 重生成端到端（网关长输出超时，需分阶段生成或修复网关）；UI 上"为旧项目触发真实 LLM 重规划"按钮（有意未做）；审批按钮仍为后续（§8.4/§12.4）；XINTEG 真实验证仍需执行层/CI（§5.4）。

---

## 15. v6.2 追补（2026-12-17 晚）：可视化二轮重构——按模块 × 四阶段泳道细看任务与模块关联

### 15.1 这次改动的直接原因

v6.1 虽然让旧项目也能看到模块化 DAG，但实际打开页面仍有四个可读性问题，用户明确指出"还是原来的样子 / 看不到 DAG / 不够细"：

1. **默认视图不是 v6 图**：前端默认 `dagViewMode` 仍是旧的 `topology`；旧项目没有 `architecture_plan.json` 时更直接空窗，需要用户自己切到"架构视图"。
2. **图里看不到"每个模块的小任务"**：v6.1 的架构视图只在模块卡片上显示"完成 x/y"，任务清单要点开右侧详情才有；用户无法在同一屏确认"这个模块包含哪些任务、分别处在什么阶段"。
3. **旧视图是三层树（策划方案 → 模块 → 小任务）**：它把任务收在树节点里，模块之间的依赖、仲裁、契约关系在树上看不见，不适合按"模块联调"来读。
4. **分层不清、横向拥挤**：模块图原先无波次带、无顺序标签；四阶段泳道与右侧详情并排时列宽不足，Studio 内嵌时只显示前两列，每个阶段的任务列被裁掉，看起来像"没有 DAG"。

因此 v6.2 的重点不是再造一套调度规则（调度仍以 v6 的 `architecture_plan` + E1/E8 为准），而是**把已有的模块/任务/跨模块关联重新投影成可读的两张视图**：`架构视图`（看模块之间怎么连、波次怎么走）与 `四阶段泳道`（看每个模块在四个阶段里有哪些任务、还差什么）。

### 15.2 信息架构：为什么是"模块 × 四阶段"而不是"策划 → 模块 → 任务"三层

新增的第二层视图 `四阶段泳道`（`data-dag-view="swimlane"`）的读法是：

- **每一行 = 一个模块**，行头包含：模块 ID 与标题、状态（已完成/进行中/未开始/部分完成）、P0 等质量档、所属执行组、`W波次` 与 `#全序`、完成数、跨模块关联数、前置/下游模块 chips。
- **每一列 = 一个执行阶段**：阶段 1 工程搭建 → 阶段 2 并行制作 → 阶段 3 模块整合 → 阶段 4 终验发布。阶段来自任务既有字段（goal / task_kind / 阶段规划），不是前端凭空拆的；没有任务的格子保持空白，不伪造任务。
- **行与列的交叉格 = 该模块在该阶段的小任务卡片**：卡片显示任务 ID、标题、P0/质量档/Q3 档位、状态、`#n` 模块内依赖批次。点击任务卡片，右侧详情显示任务验收重点、所属模块、执行组、依赖、质量档等。
- **行顺序 = 硬依赖波次 + 全序**；同一波次内可并行。模块的 `W1/W2/W3` 与 `#1..#N` 同时标在行头和架构视图的波次带上。
- **关联不藏在树里，而是三处显式呈现**：
  1. **行头 chips**：前置模块（依赖）与下游模块；
  2. **顶部模块关联矩阵（可折叠）**：行 = 上游/来源，列 = 下游/接收；格子里的 `D` = 硬依赖（决定波次）、`A` = 仲裁、`C` = 契约；点格子打开右侧"跨模块关联"详情，逐条列出链路与联调符号；`D/A/C` 来自 v6 架构的 `module_depends_on`、仲裁与契约关系，不是任务 `depends_on` 的简单拼接；
  3. **联调检查点侧带**（架构视图 + 泳道底部）：若有 XINTEG 节点则按模块列出；旧项目只读回填没有 XINTEG 时明确为空，不补造。
- **架构视图同步增强**：模块按硬依赖分波次，画成带标题的横向波次带（`第 1 波 / 第 2 波 / ...`）；模块卡片显示 `W波次·#全序`，卡片内直接列出全部小任务（含 `#n` 批次）；跨模块连线保留 `dependency`（实线）、`arbitration`（紫）、`contract`（黄）图例，可切换过滤；点击模块、任务、联调节点或关联边都能在右侧/下方详情查看。

这正好回应了用户反对的"四个平行模块 + 每个模块后面一大堆积木式小任务、模块之间没有联系"：本设计中**任务永远挂在所属模块内**，模块之间通过 D/A/C 关联、波次带、矩阵和行头 chips 明确相连；并行只发生在同一波次内，跨波次依赖必须等待。

### 15.3 后端投影契约（只读、不改变执行事实）

新增 `orchestrator/topology.py` 的纯函数 `build_arch_ordering(architecture)`，对每次拓扑请求即时计算并附加到 `architecture.ordering`：

```json
{
  "waves": [{"index": 0, "module_ids": ["BOOTSTRAP"]}, ...],
  "module_order": [{"module_id": "...", "wave": 0, "order": 1}],
  "task_batches": {"BOOTSTRAP": [{"seq": 1, "task_ids": ["TECH-001"]}], "...": [...]},
  "wave_count": 3,
  "cyclic_modules": []
}
```

- 波次只考虑 **硬依赖**：`task.depends_on` 且对应源任务属于另一模块，或显式 `module_depends_on`；同波次按计划/模块原序稳定排序；`contract`/`arbitration` 软关联不参与波次，也不制造环。
- 模块内任务 `seq` 由 **同一模块内**的 `depends_on` 最长路径层号计算（1 起），同层并行，不依赖外部模块任务的编号；因此 `#1/#2` 是"模块内依赖批次"，不是全局执行顺序。
- 去重、忽略自边与未知任务引用；若模块依赖成环（异常计划），先把强连通分量缩成一个波次（环上模块统一标 `cyclic: true` 并列入 `ordering.cyclic_modules`），下游模块仍排在其后，输出稳定顺序、绝不递归到死循环；`ordering.method` 仍为 `dependency_waves`，不另造 fallback 方法名。
- `ordering` 只是展示排序信息，**不写 `architecture_plan.json`、不参与 E1 派单、不改变 CPM/减重/验收**；任务状态、标题、阶段仍取自 `TaskRecord` 与 plan 投影。
- 旧项目 `legacy_backfill` 同样计算 ordering：8 模块、3 波次（BOOTSTRAP → GDD-M01..M06 → ACCEPTANCE）、39 个任务、`task_batches` 中 GDD-M01 有 12 个任务、GDD-M02 有 `#1/#2` 两批。

### 15.4 前端实现要点

- `frontend/app.js`：`archViewState.view` 默认 `"architecture"`；新增 `buildPhaseSwimlaneHtml`、`buildPhaseLaneHtml`、`buildPhaseMatrixHtml`、`buildPhaseSideBandsHtml`、`bindPhaseEvents`、`renderPhaseSwimlane`，并接入 `renderArchitecture`、`refreshTopologyView`、`redrawActiveDagEdges`、`setDagViewMode`（切到"四阶段泳道"即渲染）。
- 移除旧的"模块脉络"树面板（`模块脉络` 文案与 `renderArchTree` 的展示入口不再出现）；模块卡片/任务细节统一进 `buildArchDetailHtml`，并在 `architecture` 与 `swimlane` 两个视图之间复用。
- 交互：点击模块行头聚焦模块（右侧详情显示模块任务、四阶段分布、全序/波次/前置下游、跨模块关联）；点击任务卡片查看任务详情；点击矩阵格显示该模块对的全部关联链路；点击联调节点显示触发任务/联调符号/检查项；再次点击取消聚焦；`Ctrl + 滚轮` 缩放、拖拽平移（架构视图）；"适应"按钮重置缩放。
- `frontend/index.html`：视图切换默认仍显示 `架构视图`，新增 `四阶段泳道` 按钮；`data-dag-view` 标记视图；静态资源版本号随本次更新。
- `frontend/styles.css`：
  - 架构图修正波次标题定位（`.arch-wave-band-title` 绝对定位，不再叠在左上角）；
  - Studio 内嵌与直接打开都把"泳道 + 详情"改为上下布局（`.phase-main { flex-direction: column }`，详情槽 100% 宽、最大 300–320px 高），泳道横向铺满，四阶段全部可见；直接页 `992px` 画布置于 `1012px` 滚动容器内，无横向裁切；
  - 泳道/表头对齐为 `184px + repeat(4, minmax(150px, 1fr))`，`phase-board-inner` 最小 820px；Studio 内嵌 852px 容器下 4 列完整显示（150px 阶段列宽下标题用省略号，悬停/详情可读全文）。
  - Studio 内嵌时关联矩阵默认折叠（避免矩阵占满首屏把泳道挤到折叠线以下）；直接打开时默认展开。用户可随时点开，矩阵内容与交互完全一致。

### 15.5 后果、风险与对策（v6.2）

| # | 后果 / 风险 | 对策 | 残余 / 诚实边界 |
|---|---|---|---|
| W1 | 新增泳道后页面信息更密，150–160px 的阶段列宽使长标题/长阶段名截断 | 卡片标题用两行省略 + `title` 全量；阶段名可读主标题，详细说明在表头 `title` 与详情；架构视图仍可用 67%→放大和平移读全图；矩阵可折叠 | 1600×1000 下首屏只能看到 1–2 个模块的完整行，需要纵向滚动；未做虚拟滚动 |
| W2 | 波次/批次是展示推导，可能与用户直觉或未来调度不同 | 只从硬依赖推导；软关联不入波次；`ordering` 只读、不写 plan；单测覆盖并行/环/重复边/未知依赖；界面文案说明"行 = 模块（按硬依赖波次与全序），任务 #n = 模块内依赖批次" | 若执行层自行调整并行策略，界面显示的波次仍是计划图语义，不代表运行时的真实并发 |
| W3 | 矩阵聚合了模块对，可能把多条任务级依赖压成一条，看起来"少"了 | 格内显示 D/A/C 代码与数量，点开详情的"包含的链路"列出逐条任务级链路（如 BOOTSTRAP→GDD-M01 1 条硬依赖；GDD-M02→M03 等按真实 plan 聚合）；行头保留前置/下游 | 旧项目 `legacy_backfill` 没有真实 XINTEG 记录，检查点显示 0/0；矩阵是回填关系而非 LLM 新图 |
| W4 | 旧项目仍只有只读回填图（8 模块），不是 LLM 15 模块新图；在新项目上实际跑的也可能是确定性回退图 | 横幅/来源/`backfill_mode` 明确标出；`test_legacy_execution_unchanged_and_display_backfill_is_readonly` 保证不参与 E1/减重/派单 | 真实 LLM 建图当前未成功（网关长输出超时），因此"由聪明严谨的大模型画 DAG"只完成了接口、校验、修复、回退与模型中心接入，端到端真图仍待网关修复或分阶段生成（见 §14.6 V4） |
| W5 | 用户会以为"执行层已接管检验/合流/入库" | **仍然不是全自动**：本期给 E1 顶层加了 `delivery_directive`（自检/合流/入库/回执责任、目标分支、回执 schema、`merge_audit_receipt` 校验）+ 能力声明；L2 的 `engine.py` 仍保留 E8 独立验收门（`l2_keeps_e8_gate: true` 默认），只有收到合法回执并通过 git ground truth 校验才跳过 L2 重建/合流；执行层代码（`execution_plane/`）未改，不能假定它会自动遵循指令 | 若执行层不实现回执/合流，L2 会走旧 E8 回退，不会丢保护；真正"全部交给执行层"还需下一轮改执行层并在部署中把 `l2_keeps_e8_gate` 置 false；本仓库 `orchestrator_runtime.yaml` 的 `delegation.target_branch` 已改为 `new-SE`，代码默认仍为 `main`，换仓库必须显式配置 |
| W6 | 配置/默认分支误用可能把产物合到错误分支 | `orchestrator_runtime.yaml` 的委托目标分支设为 `new-SE` 并加注释；`build_delivery_directive` 从 config 读取；回执校验强制 `target_branch` 与配置一致 | 默认值（未配置时）仍是 `main`，仅当部署方忘了配置才触发；本任务仓配置已为 `new-SE`，本次提交只 push `new-SE` |
| W7 | 审批/减重交互仍缺 UI 按钮；旧项目没有"触发 LLM 重画"按钮 | 减重规则/API/CLI 与文档已就绪，审批接口为后续；旧项目刻意只读回填以避免破坏在途执行 | v6.1 以来一直如实列为未做；v6.2 未改变 |

### 15.6 验证记录（v6.2）

- **全量回归（最终）**：`.team/full_test_v62.log` → `Ran 482 tests in 831.823s` → **`OK (skipped=6)`**（476 passed / 6 skipped / 0 failed）；其中包含本次新增的 `tests/test_arch_ordering.py` 11 项与更新的 `test_viz_topology`/`test_arch_viz_frontend`。
- **后端**：`python -m unittest tests.test_viz_topology tests.test_arch_ordering -v` → **27 tests OK (skipped=2)**；`test_arch_ordering.py` 11 项覆盖波次、并行稳定序、硬依赖跨模块、软关联不造环、模块内批次、确定性、环标记不挂起、重复/自边、空模块、未知依赖、缺失任务仍按 module_depends_on 排序。
- **前端单测**：`node tests/test_arch_viz_frontend.mjs` → **641 checks OK**（含泳道 HTML：8 行/39 任务/4 阶段表头/32 单元格/8×8 矩阵/27 关联、seq chips、矩阵与模块点击、矩阵折叠选项、Studio 布局 CSS、旧"模块脉络"不再出现、旧三层树不被默认渲染）。
- **真实 HTTP + Headless Chrome 现场**（`run_all.py`：Studio 8080 + L2 8081 + L3 8082，真实旧项目 `proj-546523`；*.team/live_ui_check_v62.mjs*）：**25/25 PASS，unexpected errors=0**（已知既有 `proj-25e762` 404 噪声过滤并记录）。检查项：直接编排页默认架构视图、波次带 6 个/顺序 chips 8 个、8 模块 39 任务、点击模块/矩阵、切到四阶段泳道后 8 行/39 个不重复任务/4 个阶段表头/32 个单元格/8 行矩阵/27 个关联格/任务 `#1` 与 `#2` 批次/前置 chips、无横向裁切；Studio iframe 架构视图缩放 85%、泳道 852×620 内 8 行/39 任务/8 矩阵行、`mainDir=column`、board 832 ≤ scroller 852。
- **截图（随提交放在 `docs/assets/v6.2/`）**：
  - ![Studio 内嵌架构视图：波次带 + 既有模块 DAG（85%，旧项目只读回填）](assets/v6.2/01_studio_arch_swimlane.png)
  - ![独立编排页架构视图：6 个波次带、8 模块、39 任务、W/# 顺序与跨模块边（67%）](assets/v6.2/02_orchestrator_arch_wave.png)
  - ![四阶段泳道（直接页）：顶部模块关联矩阵（D/A/C）+ 8 行模块 × 4 阶段 + 任务小卡与 #批次](assets/v6.2/03_orchestrator_phase_swimlane.png)
  - ![Studio 内嵌四阶段泳道：矩阵默认折叠，首屏直接看到模块 × 阶段与任务卡](assets/v6.2/04_studio_phase_swimlane.png)

### 15.7 已知缺口与下一步（不粉饰）

1. **执行层是否真的"接单"尚未端到端验证**：本期给执行层的实际输入仍以现有 E1 合同为主体，新增顶层 `architecture_directive`、`quality_directives`、`delivery_directive` 和 `capabilities`；E1 系统提示中加入了 v6 模块/任务/交付指令的阅读约束。但 `execution_plane/` 的 agent 未改成真正执行"自检 → 合流 → 入库 → 回执"的代码，当前只是**合同与审计侧**就绪；在实测中若执行层仍按旧方式回交，L2 的 E8 门会继续工作。要把"检验/合流/入库全部交执行层"真正落地，需要下一阶段改执行层工具与沙箱，并在确认回执覆盖率后把 `l2_keeps_e8_gate` 置 `false`（默认保持 `true` 是安全回退，不是遗漏）。
2. **真实 LLM 画 DAG 未端到端成功**：模型中心已有 DAG 架构师角色、可切换模型/测试连接；`architecture_planner.py` 有 schema 校验、修复、重试和确定性回退。最近一次真实网关调用完整建图 180s 超时（输出 ≥2048 tokens 即挂起），所以现场看到的旧项目图是只读回填、新项目默认是确定性回退图，并非 LLM 现场重画；这需要修复网关长输出或改为分阶段生成。
3. **旧项目只读回填**：`proj-546523` 的 8 模块/39 任务来自既有 handoff/tasks 的只读回填，不会触发真实重规划；若希望旧项目也变成 15 模块新图，需要走"冻结在途 → 重规划 → 切换执行计划"的迁移流程（§12.6），本期未做。
4. **减重审批按钮与"检查/合流/入库"人工确认 UI 未做**：`AUTO/HUMAN/FORBIDDEN` 规则、`/api/projects/<pid>/descoping/...` 接口、CLI/报告已有，但前端无按钮/弹窗；自动档与不下发 `HUMAN` 的流程是安全的默认行为。
5. **旧项目 `legacy_backfill` 的 XINTEG 为空**：不伪造联调检查点；页面显示 0/0 并标注未生成。只有真实 `architecture_plan`（新项目或迁移后）才有 XINTEG 与模块级联调记录。
6. **更完整的设计评审/审计记录**：本轮审计发现的主要缺口已汇入 §14.6 与本节 W5–W7；若需要"逐条需求 → 文件/接口/测试"的验收矩阵，可另出一份独立核对表（当前报告 §5–§9、§15 已覆盖主要契约与验证命令）。

## 16. v6.3 追补（2026-12-18 凌晨）：五雷点复核后的**纯编排层**修复与边界

### 16.0 范围声明（先读这一条）

本轮任务约束是"**只修复编排层问题，不要修改其他层**"。因此在追补开始时，v6.3 早期曾提交/改动的执行层文件（`execution_plane/ai.py`、`execution_plane/service.py`、`execution_plane/total_store.py`、`se_contracts/model_pool.py` 及对应测试适配）**已全部回退到 `new-SE` 的基线**，并在 `d9a2e35` 上形成纯编排层 v6.3 提交（备份 tag `backup/v63-scoped-65baf7a`、`backup/v63-local-0f1d9c7`）。推送前发现远端 `new-SE` 已前进到 **`b53b9dd`**（执行层 E12 与委托/E8 契约改动），因此最终交付不是简单 rebase，而是把 v6.3 的六文件净改动重放到 `b53b9dd`，并对双方都改过的 `orchestrator/engine.py` 做三方合并（上游委托/E8 改动全部保留，见 16.2）。**最终提交相对 `b53b9dd` 只改：**

- `orchestrator/e1_planner.py`、`orchestrator/e8_receiver.py`、`orchestrator/engine.py`（含上游 `b53b9dd` 的全部改动 + v6.3 子集返工合并）、`orchestrator/execution_channel.py`；
- `tests/test_v63_selective_rework.py`（新增）；
- 本文档 §16。

**执行层（L3）与契约层（`se_contracts`）、前端、请示层、合流器、模型池一律未改。** 因此下面凡涉及"L3 仍整组重置""L3 模型调用 429 未退避""成本未下降"的结论都是真实残余，不因编排层加了字段而消失。上一版文档的 §16 中关于 `execution_plane/*`、`_apply_rework_carryover`、`Model.max_attempts`、`SE_EXEC_AI_RETRY_*` 的描述已作废，以本节为准。

### 16.1 五雷点复核结论：哪些做了、哪些没做

审计基线是 `32ed06e`；纯编排层 v6.3 初版相对 `d9a2e35`，最终合入的远端基线是 `b53b9dd`（上游自身又改动了执行层与 `orchestrator/engine.py`、`orchestrator/delegation_contract.py`；备份 tag `backup/v63-scoped-65baf7a`、`backup/v63-local-0f1d9c7` 与补丁 `.team/v63_local.patch` 保留）。审计结论（雷点 2 部分成立/其余四条成立）仍然成立；本轮能动的只有编排层，所以**没有任何一条被宣称"彻底解决"**：

| 雷点 | 审计判断 | 本轮编排层实际做了什么 | 仍未闭环 / 残余 |
|---|---|---|---|
| 1. 一个任务返工，整组连坐重跑 | **成立，最严重**。旧 `orchestrator/engine.py` 对整组 `task_ids` 都 `attempts_failed += 1` 并置 `FAILED` | E8 回执新增 `l2_feedback`、`failed_task_ids`、`failures`；`engine.receive_e8_package` 只对失败子集计次/置 `FAILED`，其余保持 `WAITING_VERIFY`；`group_is_ready(..., rework_ids=...)` 允许兄弟仍处于 `WAITING_VERIFY`；重派只把失败子集置 `RUNNING` 并携带 `rework_directive`；`TECH_ACCEPTED` 清掉旧返工范围 | **L3 未改**：`execution_plane/service.py::_apply_rework_carryover` 仍读取失败映射后把整组旧 `APPROVED` 项重置为 `QUEUED` 并重新生产（它不读 `rework_directive`，只在收到 `TECH_REJECTED` 时按整组回滚）。所以**编排层账本与指令已按失败子集收敛，但 L3 实际重新生成/返工的范围仍可能是整组**，节省的生产时间与 token 要等 L3 适配 `rework_directive` 或按 `failed_task_ids` 保留已批准项才能兑现。另：无失败任务可定位（构建/冒烟/INTEG/旧回执）时，编排层仍保守退回整组。 |
| 2. 组串行、没有自动推进 | **部分成立**。L2 一次可派多组，但一个 `autorun` 只拉一组，下一组需再次派发，且 L2 milestone 是人工门 | **未改调度模型**；人工 L2 门保留（质量门，不应靠删门换自动） | 仍不是无人值守流水线；`autorun` 链式循环 + 可配置的自动批准/失败熔断 + 幂等测试属于下一阶段控制面工作。HTTP 通道的 429 重试不改变串行性。 |
| 3. 固定费用高、返工成本高 | **成立**。每轮失败仍会对整组做 L1/L2，以及构建/冒烟 | 没有改 L1/L2 记账或抽样；本轮只让"编排层认为需要再生成的任务集合"变小，并给编排层控制面 HTTP 调用加了 429 退避 | **成本没有下降**：L3 仍可能重生产整组（见雷点 1）；即便 L3 未来只生产失败子集，E8 仍会对整组做 L1/L2 复验。节省重新生产不等于省复验，更不等于省总费用。需要按产物内容哈希复用已通过的 L2 结论、变更感知复验或垂直切片；且 HTTP 退避在持续限流时会**增加 wall time**。 |
| 4. 没有垂直切片，先铺全项目再集成 | **成立**。任务/INTEG/XINTEG/QA-FINAL 的生成规则决定集成在后 | **未改生成策略** | 只改编排层无法让"先做小切片"落地：需要执行层交付最小可运行产物并定义切片验收契约，否则会变成跳过验收。建议下一阶段单独立项 `pilot_profile`（范围、退出标准、与全量重规划的切点），不在本轮硬塞。 |
| 5. 失败反馈质量差；429 不重试/无退避 | **成立**（但 429 要分两层看） | ① 反馈：`run_l2_group_reviews` 输出逐任务 `feedback`（`ac_id`/缺陷类型/`evidence`/`fix_hint`）；QA 模型失败也给逐任务反馈；老字段 `failures` 的 `[TID] ...` 文案追加"修复建议：..."，**并新增 `evidence["failures"]` 让未改动的 L3 也能按既有解析器把建议送到对应 item**。② 编排层控制面：`HttpExecutionChannel` 对 429/5xx/连接错误按指数退避 + `Retry-After` 重试（默认 3 次尝试、0.2s 基、5s 封顶，可配）。 | **L3 模型调用 429/超时仍无退避**（`execution_plane/ai.py` 未改）；L2 QA 模型自身 429 未加退避；反馈质量仍取决于 QA findings 是否准确（L2 QA 输出 schema/提示词未改，模型失败时只能给通用"重新验证"提示）；构建/冒烟/INTEG 级失败仍是组级粗粒度反馈。因此本条是"编排层反馈链路 + 编排层 HTTP 控制面"已改善，不是全链路闭环。 |

### 16.2 实际改了什么（代码级，全部在编排层）

**1) `orchestrator/e8_receiver.py`：逐任务反馈与旧 L3 兼容**

- `run_l2_group_reviews` 新增局部 `l2_feedback: Dict[tid, List[str]]`，返回 `feedback`（仅保留非空）；每个非 `REQUIREMENT_DEFECT` 的失败 finding 组装 `验收项 <ac_id>；修复建议：<fix_hint>；证据：<evidence>`（按存在字段拼接）；FAIL 无 findings 时用 `notes` 兜底；QA 模型异常时写入"L2 QA 模型调用失败：…；请重新验证本任务产物。"。
- 既有 `failures` 仍是 `[TID] ...` 行，但正文改为 `evidence or fix_hint or ac_id`，并在 `fix_hint` 存在且不同时追加 `；修复建议：<fix_hint>`。这样无需改 L3，旧 `_extract_e8_failure_feedback` 按 `[TID]` 解析也能拿到 hint。
- `receive_e8_package`：`E8_L2_QA_MODEL_FAILED`（retryable）的 evidence 加 `l2_feedback`、`failed_task_ids`、`failures: list(l2_failures)`；`E8_L2_QA_FAILED` 的 evidence 加 `l2_feedback`、`failed_task_ids`、`failures: list(failures)`。`l2_feedback` 是事实真源；`failed_task_ids = sorted(l2_feedback)`。

**2) `orchestrator/engine.py`：失败子集记账/重派/返工指令**

- 新增纯函数 `_failure_rework_task_ids(evidence, task_ids)`：优先 `failed_task_ids`/`rework_task_ids`；再按 `l2_feedback`/`l2_failures`/`failures` 的字典键或 `[TID]` 前缀推断；再按 `l1[tid].passed is not True` 推断；**推断不出就返回整组**（不猜、不误放行）。只返回仍属于当前组 `task_ids` 的 ID，并保持原组任务顺序。
- `TECH_REJECTED`：只对 `failed_ids` 累加 `attempts_failed` 并置 `FAILED`（达到 `policy.max_attempts` 时 `WAITING_DECISION/RETRY_EXHAUSTED`）；同组其余任务置 `WAITING_VERIFY`、不计次；派发记录写 `rework_task_ids` 与 `rework_feedback`。
- `TECH_ACCEPTED`（及非拒绝分支）：清掉 `rework_task_ids`/`rework_feedback`，避免旧范围污染下一次新授权。
- `dispatch_ready_groups`：候选组用 `rework_ids` 做 `group_is_ready` 与尝试上限检查（只看返工子集）；重派只把返工子集置 `RUNNING`；E1 payload 仅在返工时加顶层 `rework_directive = {task_ids, failed_task_ids, l2_feedback}`；派发记录含 `rework_task_ids`。

**3) `orchestrator/e1_planner.py`：`group_is_ready` 支持返工范围**

- 签名新增关键字参数 `rework_ids: Optional[Iterable[str]] = None`（向后兼容）。有 `rework_ids` 时，非返工成员额外允许 `WAITING_VERIFY`（其余仍须 `PENDING/READY/FAILED`）；无 `rework_ids` 时与旧行为一致。

**4) `orchestrator/execution_channel.py`：编排层 HTTP 控制面 429/5xx 退避**

- 新增 `_parse_retry_after(value, *, now=None)`（delta-seconds 或 HTTP-date；负数/NaN/inf/非法回退 None）、`_http_retry_delay(attempt, retry_after=None, *, base_sec=0.2, max_sec=5.0, now=None)`（指数 `base*2**attempt`、尊重 `Retry-After`、封顶、`base=0` 不等待）、`_env_float`。
- `HttpExecutionChannel.__init__` 新增 `request_attempts=3`、`retry_base_sec=None`、`retry_max_sec=None`；env `SE_ORCH_HTTP_MAX_ATTEMPTS`（1–6，默认 3）、`SE_ORCH_HTTP_RETRY_BASE_SEC`（0–60，默认 0.2）、`SE_ORCH_HTTP_RETRY_MAX_SEC`（0–300，默认 5.0）。`_request` 对 429/500/502/503 与 `URLError`/超时/连接错误重试；读 `Retry-After`；`delay>0` 才 sleep；HTTPError 读后 `close()`，消除 ResourceWarning。仅编排层发往执行层的控制面 HTTP，不是 L3 的模型请求。

**与上游 `b53b9dd` 的合并说明**：`b53b9dd` 已给 `orchestrator/engine.py` 带来委托回执 Git 真值、`grouping_projection`、E8 `delivery_index_matches` 校验、owner 守卫重构等改动，并改动了 `orchestrator/delegation_contract.py`、`execution_plane/*`、`orchestrator_runtime.yaml`、`run_all.py`、`se_contracts/hashing.py`。合并方式：以 `b53b9dd` 为基线，5 个上游未改文件直接取 v6.3 版本；`engine.py` 用 `git merge-file`（base=`d9a2e35`，ours=`65baf7a`，theirs=`b53b9dd`）三方合并，**唯一冲突**在 `dispatch_ready_groups` 的 `e1_payload["capabilities"]` 赋值：保留上游动态逻辑（默认仅 `delivery-directive/v1`，有 architecture 时前置 `arch-directive/v1`、`quality-directives/v1`），随后保留 v6.3 的 `if rework_ids: e1_payload["rework_directive"] = ...`。合并后 `engine.py` 相对上游净增 84 行/改 9 行，均为 v6.3 的 `_failure_rework_task_ids`、返工子集派发/记账、`rework_directive`、`rework_task_ids` 透传；上游 159 行改动全部保留。

**范围核对**：最终树 `git diff --stat b53b9dd` 应为 6 个文件（4 个 `orchestrator/*.py` + 本测试 + 本文档）；无 `execution_plane/`、`se_contracts/`、`frontend/`、`deliberation/`、`orchestrator_runtime.yaml`、`run_all.py`、`orchestrator/delegation_contract.py` 的相对基线变更（这些文件里的上游改动属于 `b53b9dd` 本身）。

### 16.3 后果、反例与不会宣称的事

1. **"记账收敛"≠"生产收敛"**：E2 只重派失败子集，但旧 L3 的 `_apply_rework_carryover` 仍会把整组 `APPROVED` 重置。可能出现"编排层只把 `SYS-001` 当失败（`attempts_failed=1`，兄弟 `WAITING_VERIFY`），L3 实际把兄弟也重新生成"的情况。这是范围约束下的已知不一致，必须在 L3 适配后才会消除；本轮不宣称省时/省钱。
2. **旧 L3 收到 `rework_directive` 会忽略未知字段**：E1 顶层新增键对旧解析器是增量的；真正让旧 L3 反馈改善的是 `evidence["failures"]`（旧格式 `[TID]` 行，现带 fix_hint），不是 `l2_feedback`。
3. **失败子集推断的边界**：如果 L2 QA 只给 group 级 `detail` 或 `l1` 全过但构建/冒烟失败，`_failure_rework_task_ids` 返回整组；这是安全优先。若 QA 漏报某受影响兄弟，它会被当作"保留"（`WAITING_VERIFY`）——上游变更使旧批准失效时仍须通过需求变更流程重开，不能依赖保留逻辑。
4. **E8 仍复验整组**：即使 L3 未来只重生产失败项，`receive_e8_package` 仍会对组内全部任务做 L1/L2（没有做变更感知复验或哈希缓存），所以雷点 3 的"固定复验成本"仍在。
5. **HTTP 退避的代价**：持续 429/5xx 时默认最多 3 次尝试、2 次等待（0.2+0.4 秒，遇 `Retry-After` 可能到 5 秒封顶），会拉长单次控制面调用；重试仍受原 `max_attempts`/错误映射约束；`SE_ORCH_HTTP_*` 只影响本通道。它不能防止 L3 模型侧限流。
6. **尚未做**：L2 milestone 自动批准/多组链式 autorun、垂直切片、L2 QA 提示词/schema 增强、成本账本/风险分级抽样、前端审批按钮。这些要么在别的层，要么需要独立设计与授权。
7. **兼容性**：新增字段全为可选；`group_is_ready` 新参数默认 None 保持旧行为；旧 E8 回执无 `failed_task_ids` 时退回整组；`rework_directive` 只在返工时出现，正常 E1 字段不变。

### 16.4 验证记录（全部为本地虚拟测试；不调用真实外部服务）

- **最终合并树（`b53b9dd` + v6.3 净改动）编译**：`python -m py_compile orchestrator/engine.py orchestrator/e1_planner.py orchestrator/e8_receiver.py orchestrator/execution_channel.py orchestrator/delegation_contract.py` → 通过（`COMPILE=0`）。
- **最终合并树新增测试** `tests/test_v63_selective_rework.py`：**11 项，全部通过**（`.team/merged_v63.log`：`Ran 11 tests in 10.489s` → `OK`，`EXIT=0`；`d9a2e35` 上初版为 10.448s 同样通过）：
  - `TestFailureReworkScope`（3）：显式子集、从 `l1`/`[TID]` 派生、组级失败回退整组；
  - `TestGroupReadyWithReworkScope`（3）：返工子集可含失败任务且允许兄弟 `WAITING_VERIFY`、返工任务自身不可重试、上游依赖未满足仍阻塞；
  - `TestL2GroupFeedback`（1）：fake QA 返回 FAIL+fix_hint，断言 `review["feedback"]["SYS-001"]` 与 legacy `review["failures"][0]` 都含 "save slot"（逐任务反馈 + 旧 L3 兼容）；
  - `TestOrchestratorHttpRetry`（3）：退避封顶与 `Retry-After` 数值/HTTP-date/非法值、本地 `ThreadingHTTPServer` 两次 429 后 200（patch `time.sleep` 断言 `[0.25, 0.25]`、共 3 次调用）、持续 429 在 `request_attempts=2` 时 2 次调用无 sleep 并抛 `OrchestratorError(ERR_EXEC_CONFLICT)`；
  - `TestSelectiveReworkEndToEnd`（1）：真实编排层状态机 `load_project → G1 → dispatch → L3 mock 产物 → E8 部分任务 FAIL → receive_e8_package → 再次 dispatch`；断言失败任务 `attempts_failed=1/FAILED`、兄弟 `WAITING_VERIFY`/不计次、重派 E1 payload `rework_directive.task_ids=[failed_tid]` 且 `l2_feedback` 带 "补齐 update/render 循环"、`evidence["failures"]` 带 `[failed_tid]` 与 fix_hint、重派后兄弟仍 `WAITING_VERIFY`。**范围说明**：该 E2E 使用 `integration_owner="orchestrator"` + mock 验证开关，走旧 E8 语义；它不验证 `execution_plane` 的 `_apply_rework_carryover`（该代码未改，仍整组重置），也不调用真实 L3/网络。
- **最终合并树上游/委托回归**：`tests/test_new_se_execution_contract.py` → `.team/merged_newse.log`：`Ran 4 tests in 25.909s OK`；`tests/test_delegation_contract.py` → `.team/merged_deleg.log`：`Ran 12 tests in 8.084s OK`。说明合并后的 `engine.py` 仍满足上游新契约。
- **最终合并树相关子集**（`.team/merged_subset.log`，含 `test_decoupled_architecture`、`test_delegation_contract`、`test_descoping`、`test_e8_harness_refresh`、`test_e8_smoke_scope`、`test_engine_descoping_flow`、`test_orchestrator_execution_bridge`、`test_v6_architecture`、`test_v6_delegation_adapter`，共 **118 项**）→ `Ran 118 tests in 133.740s`，`FAILED (errors=6, skipped=1)`。**6 个 ERROR 全部是测试 teardown 的 `PermissionError: [WinError 32] ... execution.sqlite3`**（`test_decoupled_architecture.test_07_independent_l3_server_and_studio_reverse_proxy` 1 个 + `test_v6_delegation_adapter` 5 个），无 FAIL、测试体断言均通过；来自上游 `execution_plane/total_store.py` 在 Windows 未关闭 SQLite 连接，该文件不在本轮范围，未改。
- **最终合并树返工/恢复补充回归**（`.team/merged_rework_extra.log`，含 `test_l3_review_rework`、`test_contract_parity_and_rework`、`test_review_excerpt_feedback`、`test_restore_version`，共 34 项）→ `Ran 34 tests in 14.075s`，`FAILED (errors=23)`；**23 个 ERROR 全部是 teardown 的 `WinError 32`**（L3 与 restore 临时 SQLite 文件未关闭），无 FAIL、断言全过。
- **全量回归（最终合并树）**：`.team/full_test_v63_b53b9dd.log` 已运行到 `test_restore_version` 附近（中途已看到 `test_integ_runtime` 3 个 ERROR、`test_model_pool` 2 个 FAIL、`test_restore_version` ERROR 等）；尚未跑完，用户于 2026-12-18 00:57 明确要求"测试明天弄、先上传"，故本轮按指示先提交推送，**全量最终汇总与失败归类留待明日补跑**，不宣称最终全绿。**此前在 `d9a2e35` 上的纯编排层树全量结果（供对照，不代表最终合并树）**：`.team/full_test_v63_scoped_final.log` → `Ran 592 tests in 1010.297s`，`FAILED (failures=7, errors=90, skipped=7)`，`EXIT=1`。**不是全绿，也不把责任推给"环境"了事**；逐条归类如下：
  - **90 个 ERROR：全部是测试 teardown 的 `PermissionError: [WinError 32]`**（未关闭的 SQLite 句柄，临时目录清理失败），集中在 `execution_plane/total_store.py` 的基线实现与旧测试的 `sqlite3.connect` 用法；`AssertionError` 计数为 0。这些文件不在本轮范围，未改。在 Linux/CI 或关闭连接后这些清理错误不应出现。
  - **7 个 FAIL：均不是本 diff 的 4 个 `orchestrator/*.py` 引入**。① `test_autorun_parallel` 的 `test_real_service_parallel_dependency_and_discipline_gating`、`test_real_service_workers_one_is_serial`，以及 `test_l2_l3_model_resilience` 的 `test_l3_autorun_isolates_item_failure_and_retries_recoverably`：断言收到 `TOTAL_QA_CONFIG_UNAVAILABLE`（"live 模式下 total_qa 仍为 mock"）——来自 `d9a2e35` 默认 `integration_owner="execution"` + 合流器要求真实 total_qa，而这 3 个旧用例沿用 mock；② `test_model_pool` 的 3 个 roundtrip 用例：基线 `se_contracts/model_pool.py` 与 L3 roster 字段不一致；③ `test_write_scope_guard` 的 `test_all_in_scope_batch_still_materializes`：Windows 下 `landed_files()` 返回反斜杠路径而断言写的是正斜杠。
  - **基线对照**：① 在干净 `d9a2e35` 归档（`.team/baseline_d9a2e35/`，未入库）上单跑这 7 个失败用例所在类（9 项，`.team/baseline_fail_check.log`）→ `FAILED (failures=5, errors=7)`：上述 3 个 total_qa 相关用例、`test_real_l3_roster_roundtrip`、`test_all_in_scope_batch_still_materializes` 以同样的断言失败；其余 error 是归档缺少未入库的运行期配置（`.execution_plane/_default`）与同样的 WinError 32。② 上一轮 rebase 后（`a1d5f49`，当时还保留着对执行层的兼容补丁与测试适配）的全量 `.team/full_test_rebased.log` 为 `Ran 597 tests`、`FAILED (failures=6, errors=2, skipped=7)`，其中 6 个失败名与当前一致（少掉的那 1 个正是被我们回退了测试适配的 `test_l3_autorun_isolates...`）；本轮回退执行层修复后，WinError 32 的 90 个清理错误随之回来。**结论：编排层改动没有新增失败；但最终树的全量套件仍非绿色，7 failed / 90 errors 的真实状态必须如实报告，不能宣称"全量通过"。** 若要全量变绿，需要执行层/契约层 Owner 处理其 429/退避、total_qa 及 SQLite 句柄问题（不在本轮授权内）或同步测试适配。
- **未跑/不可在本轮验证**：真实模型 QA、真实 L3 重派、真实 429 限流端到端。E2E 用 fake QA 与 mock L3 产物；HTTP 重试用本地 `127.0.0.1` 测试服务器。真实 `execution_plane` 收到 `TECH_REJECTED` 后仍会整组重置（见 16.1/16.3）。

### 16.5 仍未闭环 / 下一步（按优先级）

1. **（最高）L3 消费 `rework_task_ids`/`rework_directive` 并保留已批准兄弟**：修改 `execution_plane/service.py::_apply_rework_carryover`（或等价层），在 `e8_failed` 非空时只重置失败项、保留其余 `APPROVED` 与版本/审批时间；并消费 E1 `rework_directive`（或至少 `rework_task_ids`）。需要执行层 Owner 评审；本轮按范围约束未动。
2. **L3 模型调用 429/超时退避**：`execution_plane/ai.py` 目前无退避；属于执行层范围，需单独 PR/评审（并注意默认 `max_attempts` 与预算账本）。
3. **成本与复验（雷点 3）**：按产物内容哈希缓存已通过 L2 结论、仅复验变更项/受影响依赖；L2 QA findings 要求覆盖跨任务影响面；需要 `se_contracts`/执行层配合，不能只改编排层。
4. **串行/自动推进（雷点 2）**：`autorun_group` 外层链式循环 + 可配置的 L2 milestone 自动批准策略（默认关闭）+ 失败熔断 + 并发/幂等测试。
5. **垂直切片（雷点 4）**：以 `pilot_profile` 立项，与执行层共同定义最小可运行产物及退出标准。
6. **编排层可继续做的小项**：L2 QA 输出 schema/提示词增强、成本账本/风险分级抽样、减重审批 UI（前端）、pilot 切片编排开关——待授权，不在本轮。

### 16.6 本轮交付物与分支（提交前核对）

- 代码（仅编排层）：`orchestrator/e8_receiver.py`、`orchestrator/engine.py`、`orchestrator/e1_planner.py`、`orchestrator/execution_channel.py`。
- 测试：`tests/test_v63_selective_rework.py`（11 项）。
- 文档：本节。
- 合入基线：`b53b9dd`（`origin/new-SE` 推送前最新）；v6.3 初版备份：`backup/v63-scoped-65baf7a`、`backup/v63-local-0f1d9c7`。
- 明确**不在**本轮净 diff（相对 `b53b9dd` 无变更）：`execution_plane/*`、`se_contracts/*`、`frontend/*`、`deliberation/*`、`orchestrator_runtime.yaml`、`run_all.py`、`orchestrator/delegation_contract.py`、`tests/test_execution_ai.py`、`tests/test_restore_version.py`、`tests/test_l2_l3_model_resilience.py` 等；上游对这些文件的改动属于 `b53b9dd`，原样保留。
- 只推送 `origin new-SE`；不合并 `main` 或其他分支；不 force push；`.team/` 与 `汇报材料/` 不入库。

---

## 17. v6.4：复核 e843e4c 的五雷点并修复执行层缺口（第二层 + 第三层联合虚拟测试）

### 17.1 本轮触发、基线与核查方法

- 用户要求（2026-12-18 11:17）：拉取 `new-SE` 最新版本，扫描五个雷点是否已经修完；还没修完的先回答"剩哪几个、属于哪一层"，再进行修复并汇报；最后做第二层 + 第三层联合虚拟测试；每半小时汇报一次进度；最终仍只推送 `new-SE`，不合并不推到 `main`/其他分支。
- 基线：先把本地 `new-SE` 快进到远端最新 **`e843e4c`**（`fix(execution): 剩余问题4-12 …`），工作树干净后逐项检索代码与测试。此前本地 `c6aa759` 与远端已分叉；本轮代码/测试/文档以基于 `e843e4c` 的提交 **`7059c12`** 落在 `new-SE` 上（其后仅有一个 docs-only 提交把全量回归结果回填到本节，不改代码），不包含旧分叉提交，也不 force push，不合并 `main`/其他分支。
- 核查结论（改代码前）：`e843e4c` 已修的是**执行层并发/安全/幂等/审计**——暂停撤销后的接单闸门、授权写域与本地写域取交集、返工世代让旧 QA 结论失效、`command_id` 幂等先登记、派发待发事件先落盘、用量/容量跨重启持久化、启动/周期对账、旧世代错误不污染重试计数、自动审批必须显式授权并审计。这属于"剩余问题 4–12"；**五个雷点当时仍有缺口**：
  1. **返工爆炸半径（第三层）**：编排层 v6.3 已只重派失败子集（`E1.rework_directive`），但 `execution_plane/service.py` 的 `_apply_rework_carryover` 仍整组重置 `APPROVED` 兄弟，`_receive`/本地派发也未把 `rework_directive` 传进去 → 账面上的"只重派 1 项"在 L3 仍变成整组重生产。
  2. **组串行/不能自动推进（第三层控制面，部分第二层）**：`_autorun_group_impl` 每次只驱动一个组；没有自动连续推进后续就绪组的链式循环和失败熔断；L2 milestone 仍需人工批准（`e843e4c` 只提供显式的自动审批开关，默认关闭）。本轮保留该残余（见 17.4）。
  3. **固定复验成本（第二层）**：`orchestrator/e8_receiver.py::run_l2_group_reviews` 每轮对组内所有有产物的任务重跑 L2，没有按产物哈希复用已通过结论。
  4. **垂直切片（第二层规划 + 第三层交付契约）**：全仓仍没有 `pilot_profile`/最小可玩闭环计划模式；任务与集成仍按阶段铺开。本轮保留该残余（见 17.4）。
  5. **429/超时与反馈（第三层生产调用为主）**：编排层 L2 反馈回灌与 L2 QA 退避已有；但 `execution_plane/ai.py` 的 `Model.max_attempts` 默认 1，retryable 分支直接 `continue` 无 sleep、不读 `Retry-After`。
- 另观察到 **任务内快速修复（P0-3，第三层）** 仍未做：生产仍是一轮整份 `files[]` 生成，失败后须重新 claim 整份重出，没有同会话按失败清单局部回炉；本轮保留该残余（见 17.4）。

### 17.2 本轮修复（全部落在第二层/第三层，未改前端、契约与减重策略）

#### 17.2.1 第三层选择性返工：让 `rework_directive` 真正落到 `execution_plane/service.py`

- `_apply_rework_carryover(new_group, old_group, directive=None)` 新增可选指令；新增 `_rework_scope(old_group, directive=None)`。优先级：
  1. 显式 `directive.failed_task_ids` / `task_ids`（`orchestrator/engine.py` 在重派 E1 顶层携带 `rework_directive`，`execution_plane/service.py` 的远程 `_receive` 与本地 dispatch 两处传入）；
  2. 旧组 `delivery`/`e8_audit` 中 `TECH_REJECTED` 的 `failure.evidence.failed_task_ids`（兼容不带指令的本地派发）；
  3. 都没有可信 scope → 返回 `None`，保留旧"整组重置"行为，不静默假设可以保留。
- scope = 失败 seeds ∪ `downstream_intra` 闭包（含派生 landing 项，因为它们本来就是源任务的下游）；scope 外的旧 `APPROVED` 兄弟保留 `state/state_revision/generation/versions/god_reject_count/machine_gap_count/autorun_retry_count/last_approval/model_escalation_events` 并清空 claim、保留 feedback/guidance；失败项与组内下游重置但保留版本历史。新组写 `rework_scope = {task_ids, preserved_task_ids, mode: "selective" | "legacy_full_reset"}`，便于审计。
- 安全边界：指令存在但 ids 全部不认识 → 返回 `None`（走旧整组重置），宁可多花钱也不按过期/畸形指令误保留；显式指令与旧证据不一致时以显式指令为准；无任何可信 scope 时不会从旧回执猜 scope。
- 因此 v6.3 的"E1 只重派失败子集"与 L3 的"只重生产失败项 + 同组真正依赖下游"终于一致；已批准兄弟的 `versions` 与产物体积不再被清零。

#### 17.2.2 第三层生产调用退避：`execution_plane/ai.py`

- 新增 `MAX_RETRY_AFTER_SECONDS = 120.0`、`_parse_retry_after(exc)`、`_retry_delay_seconds(spec, attempt, exc)`。
- `Model` 新增 `retry_backoff_sec`（默认 `2.0`，`ge=0, le=300`）与 `retry_max_backoff_sec`（默认 `30.0`，`ge=0, le=600`）；`Producer.max_attempts` 默认从 1 提升为 **3**（两次重试）；`Model` 基类默认 1、`total_qa` 保持默认 2。
- `Calls._call_primary` 的 retryable HTTP（429/5xx）与 timeout/connection 分支：重试前计算 `delay = _retry_delay_seconds(spec, attempt, exc)`，`if delay > 0: time.sleep(delay)`；指数退避 `base * 2**(attempt-1)`，cap 为 `retry_max_backoff_sec`；上游 `Retry-After`（数字秒）至少等其值，单次上限 120s；非法/负数/NaN 忽略；0 基线仍可跑重试循环但不等待（测试/本地闸门可配）。
- 日志包含"等待 %.2fs 后重试"；不改 429 重试分类、错误码映射与预算账本字段。注意：持久化 roster 中若显式写死 `max_attempts: 1`，仍按显式值；本改动让新生成默认值具备 3 次预算。`Retry-After` 的 HTTP-date 形式未解析（只认数字秒），按指数退避处理。

#### 17.2.3 第二层复验复用：`orchestrator/e8_receiver.py` + `orchestrator/engine.py`（v6.4 初版；R-04 修订见 17.2.5）

- `run_l2_group_reviews(..., previous_l2_reports=None)`：对每个任务计算
  `review_key = stable_json_sha256({task_id, files: sorted([(path, sha256)]), l1: t_l1_data, extra: {managed_extra_rel: sha256}, qa_config, is_mock_mode})`。
  `extra` 是 `extra_review_files` 中实际存在的工作树文件真实 sha256（不仅文件名）；`l1` 为任务的 L1 报告；`qa_config` 与 `is_mock_mode` 绑定审阅配置。
- 只有上轮 `decision == "PASS"` 且 `review_key` 相同才复用：直接沿用报告（标 `reused=True`，保留原 `review_key`），不调用 QA 模型；所有本轮新报告也写 `review_key`/`reused=False`；返回 `reused_task_ids`。**没有 key、key 不同、上轮非 PASS、上轮模型报错/异常、产物哈希变了 → 都重跑真实 L2**；无"只凭 task_id 猜缓存"。
- `receive_e8_package(..., previous_l2_reports=None)` 透传；accepted 回执、SUSPENDED/失败 evidence 都写 `reused_task_ids`，失败 evidence 仍带完整 `l2_reports`（含失败项的报告与 feedback）。`engine.py::_l2_reports_from_receipt` 从顶层或 `failure.evidence` 取上轮报告（关键路径：被拒回执的报告在 evidence 里）；`dispatch_ready_groups` 在新派发记录中保存上轮报告，`receive_e8_package` 优先从本轮 `dispatch_rec.receipt` 取，没有就取 `dispatch_rec.previous_l2_reports`。
- 这一版把雷点 3 从"每轮整组全量复验"变为"未变更且上轮 PASS 的兄弟复用，失败项/变更项才复验"；被拒后重派的 L2 调用数从"整组任务数"降到"失败项数"。局限：QA 提示词/评分标准代码本身的版本没有进入 `review_key`（只绑定 `qa_config`/模型与输入）；若 QA 判定标准在同一配置下被热改，需要再把提示词/规则版本纳入 key。本轮先保证内容、配置、L1、extra 文件变更必失效。

> 说明：以上为 v6.4 初版实现记录。QA 提示词/判定规则版本、任务上下文、有效模型/部署标识与审计字段已由 R-04 在 17.2.5 补齐；当前实现的 `review_key`、复用闸门与残余边界以 17.2.5 为准。

#### 17.2.4 测试夹具/句柄修复（非业务断言豁免）

- `execution_plane/total_store.py`：所有 `with self._lock, self._connect() as conn:` 改为 `with self._lock, closing(self._connect()) as conn, conn:`。`sqlite3.Connection` 的上下文只 commit/rollback、不关闭，Windows 上会把临时 SQLite 句柄留到 `TemporaryDirectory` 清理（`WinError 32`），也容易让随后用例出现锁竞争；`closing` 保证真正关闭。
- `tests/test_restore_version.py`：`load_plan`/`save_plan` 的 `sqlite3.connect` 改 `closing(...)` 并显式 `commit()`。纯基线 `e843e4c` 上单独运行 `test_restore_mock_source_rejected` 也会以同样 `WinError 32` 失败（在 `.team/baseline_e843e4c/` 干净 worktree 复核），故这是上游测试夹具在 Windows 的预存清理缺陷，本轮只修夹具、不改其断言。
- `tests/test_fix412_g2.py`：同类 `closing(sqlite3.connect(...))` 调整，避免在断言通过后 teardown 报错。
- `tests/test_l2_l3_model_resilience.py::TestL3ModelResilience.test_l3_autorun_isolates_item_failure_and_retries_recoverably` 的 runtime 显式 `integration_owner="orchestrator"`：该用例注入的是 mock total_qa，并在旧 E8 收件语义下断言 `ERR_EXEC_AI_PROVIDER` 后的可恢复重试；`e843e4c` 默认 `integration_owner="execution"` 时 submit 走 total merger，会在 E8 前因 `TOTAL_QA_CONFIG_UNAVAILABLE` 拒绝，测试目标（AI 调用失败隔离）无法到达。这只是显式选择旧收件路径，不放宽断言；在 `e843e4c` 纯基线上该用例同样失败（报 `TOTAL_QA_CONFIG_UNAVAILABLE`）。

#### 17.2.5 R-04（L2 复验复用质量边界，基于 `48f94df` 的 `fix/r04-l2-cache` 分支）

R-04 针对 17.2.3 初版只把产物、L1、extra、`qa_config`、`is_mock_mode` 放进 key 的缺口，补齐版本/路由/上下文绑定与可审计字段；`reused`/`reused_task_ids` 的逐任务语义和返回结构保持向后兼容。

- **`review_key` 的组成（`orchestrator/e8_receiver.py::run_l2_group_reviews`）**：在原有 `cache_schema`、`task_id`、声明产物 `files: sorted[(path, sha256)]`、`l1` 原始报告、`extra` 受管文件真实 sha256、脱敏 `qa_config`、`is_mock_mode` 基础上，新增：
  - `prompt.version`：`qa_prompt_version`/`prompt_version` 显式声明，缺省 `L2_QA_PROMPT_VERSION`；`prompt.digest`：实际 `build_l2_review_messages(...)` 消息的 sha256（提示词文本/验收条目等实际渲染输入变化都会改变它）；
  - `rules.version`：`qa_rule_version`/`rule_version` 显式声明，缺省 `L2_QA_RULE_VERSION`；`rules.impl_digest`：`get_l2_rule_implementation_digest()` 对 `_L2_QA_RULE_SOURCE_FUNCS`（`build_l2_review_messages`、`run_level2_qa`、`_call_l2_qa_model`、判定/接地/归一化/确定性检查等实际规则函数源码）的 sha256；改了判定实现但忘 bump 版本也会失效；
  - `context.digest`：`_l2_task_context_snapshot(task, t_ctx)` 的 sha256。快照包含任务字段（`task_id`/`title`/`kind`/`role`/`req_id`/`gdd_ref`/`reuse_group`/`depends_on`/`writable_paths`/`scenario_paths`/`guidance_notes`）与 QA 上下文 `pack_task_context` 的实质字段（`requirement`、`acceptance_criteria`、`canon_entries`、`adr_entries`、约束/GDD/状态事件/资产契约、reference/reuse/upstream、scenarios、`output_contract`、`previous_failures`、`guidance_notes`、`injected_faults`、`understanding_echo`、`system_interaction_matrix` 等）；排除 attempt 计数、剩余预算/限额等易变字段，避免内容未变却因轮次计数不同而误失效。`guidance_notes` 即使未渲染进提示词文本，也由该摘要强制失效；
  - `runtime`：`qa_runtime_version`/`runtime_version`、`qa_deployment_id`/`deployment_id`、`effective_model`/`effective_qa_model` 声明，以及 `configured_model`、`fallback_model`、`provider`、脱敏 `api_base`、`vision_enabled`、`expected_effective_model = declared_effective_model or configured model`、`cache_eligible`、`runtime_identity_present`、`allow_config_bound_reuse` 是否生效。`qa_config` 先经 `sanitize_l2_qa_config` 脱敏；`effective_model` 声明或实际路由模型变化会改变 key。
- **复用闸门（`_l2_previous_report_reusable`，key 相同之外的第二道校验）**：
  - 上轮必须 `decision == "PASS"`，且 `review_key` 与当前相同；旧 FAIL/ERROR/缺失 → 仅对应任务重审，其他任务不受牵连；
  - `review_audit` 必须存在且 `schema_version == L2_QA_CACHE_SCHEMA_VERSION`（`l2-qa-cache-v2`）；`source_report_id`、`source_receipt_id`、`source_receipt.origin` 非空；`reviewed_at` 必须是带时区的合法 ISO-8601；`effective_model` 非空；
  - `prompt_version`、`rule_version`、`prompt_digest`、`rule_impl_digest`、`task_context_digest` 必须与当前重算值一致；
  - live 模式还要求 `runtime_version`、`deployment_id` 与当前声明一致，且上轮实际 `effective_model` 等于 `expected_effective_model`（未显式声明时取配置主模型）；
  - live 且三项 runtime 身份（`qa_runtime_version`、`qa_deployment_id`、`effective_model`）全缺时，默认 `cache_eligible=False`，上轮报告以 `missing_runtime_identity` 重审，不复用；仅当生成与复用两侧都显式传 `allow_config_bound_reuse=True` 时才允许"配置绑定复用"（该 opt-in 及其 `eligible` 取值也进入 key，单侧 opt-in 会因 key 不同重审）。mock 模式沿用原行为，不要求 runtime 身份；
  - 任一不满足都调用真实 `run_level2_qa`；`cache_decisions[tid]` 记录 `cache_hit`、`reason`（`fresh_review` / `unchanged` / `review_key_mismatch` / `previous_decision_FAIL` / `previous_decision_ERROR` / `missing_previous_report` / `missing_runtime_identity` / `missing_review_audit` / `missing_source_audit` / `missing_reviewed_at` / `effective_model_changed` 等）及审计三元组（`source_report_id`/`reviewed_at`/`effective_model`）。"上一轮报告集为空/没有 `previous_l2_reports`"记 `fresh_review`；"有上一轮报告集但缺该 task"记 `missing_previous_report`。
- **配置不变但实际路由变化**：若配置主模型为 `qa-primary`、备用为 `qa-backup` 且未声明 `effective_model`，首轮实际由备用回答，则首轮报告审计 `effective_model=qa-backup`；次轮配置不变但主模型恢复并 PASS 时，即使静态 `review_key` 完全相同，闸门仍以 `effective_model_changed` 拒绝复用，必须重新由期望模型 PASS 后才可复用；反之若声明了 `effective_model=qa-primary` 但实际回执模型不是它，也会失效。由此把"配置声明的主/备模型选择与实际生效模型"绑定进复用条件。
- **审计字段**：fresh 报告顶层与 `review_audit` 保留 `review_key`、`source_report_id`（`l2-report-` + 来源回执 id/task/key 的摘要）、`source_receipt_id`（`l2-src-` + 来源回执摘要）、`source_receipt`（仅 allowlist 的 `origin`/`authorization_id`/`group_id`/`candidate_id`/`package_sha256`/`manifest_sha256`，经度脱敏且不复制任意 payload）、`reviewed_at`、`effective_model`、`configured_model`、`fallback_model`、`declared_effective_model`、`runtime_version`、`deployment_id`、`prompt_version`/`prompt_digest`、`rule_version`/`rule_impl_digest`、`task_context_digest`、`cache_eligible`、`runtime_identity_present`、`is_mock_mode`。复用旧 PASS 时**不重写原审信息**：保留原 `reviewed_at`/`effective_model`/版本/来源标识，只在 `review_audit` 追加 `cache_status="reused"`、`reused_at`、`reuse_count`，顶层追加 `reused=True`、`reused_at`；`cache_decisions` 命中项记录原 `source_report_id`/`reviewed_at`/`effective_model`。`qa_config`、`api_base` 与来源回执均脱敏，凭据（`api_key`、嵌套 token、带用户密码/查询密钥的 `api_base` 等）不写入报告；单测以多种假密钥断言首轮/复用轮 JSON 均不泄露。
- **回执接入**：`receive_e8_package` 将 `run_l2_group_reviews` 返回的 `cache_decisions` 作为 `l2_cache_decisions` 写入 accepted、SUSPENDED/失败 evidence（`E8_L2_QA_MODEL_FAILED`、`E8_L2_QA_FAILED`、`SUSPENDED_REQ_DEFECT`）与 `TECH_ACCEPTED` 回执，既有 `reused_task_ids` 同步保留；`engine.py::_l2_reports_from_receipt` 对历史报告的提取无需修改（本分支未改 `orchestrator/engine.py`）。旧回执没有 `review_audit`/版本字段时不会被误复用（`missing_review_audit` 等）。
- **L2 逐任务命中与 L3 重做范围分开（不写不实承诺）**：`run_l2_group_reviews` 按 task 独立计算 key/闸门；可信失败子集场景（例如 NAR-001 FAIL、SYS-001 PASS，且 L3 的 `rework_directive.failed_task_ids` 可信）只重审失败项，PASS 兄弟复用。没有可信失败子集时，L3 的 `ExecutionService._rework_scope` 返回 `None`，沿用 legacy"整组重置"行为；但这不等于 L2 必须整组重审——L2 仍逐任务判断：上轮 PASS 且 key/审计匹配的兄弟可复用，只有缺失可用上轮报告、产物/L1/上下文变化或版本变化的 task 才重审；若 `previous_l2_reports` 为空则全部 fresh。测试明确验证这两种范围以及"无可信失败子集时 L2 仍复用无变化 PASS 兄弟"。
- **R-04 残余/边界（如实声明）**：
  1. `effective_model` 来自 `reviewer_model` 回执字符串与调用方声明，是执行层自报值，不是服务端签名/不可伪造的模型修订证明。若服务端在同一 `deployment_id`/同一模型名下静默换权、灰度映射或模型别名漂移，客户端无法自动感知；必须由发布/运维流程在模型修订变化时更新 `qa_runtime_version`、`qa_deployment_id`、`effective_model`（或重建 QA 请求/版本声明），使 key 与审计失效。无显式 runtime 身份的 live 调用默认保守不复用（需显式 opt-in 才按配置绑定复用），不把"无法取得实际服务端模型版本"伪装成已绑定。
  2. `L2_QA_PROMPT_VERSION`/`L2_QA_RULE_VERSION` 默认常量不变时，提示词/规则实现的变化由 `prompt_digest`/`rule_impl_digest` 自动捕获；但若规则依赖外部数据文件、环境变量或动态插件且未进入提示词/绑定函数源码，摘要不会覆盖，需把它们纳入显式版本声明或 QA 上下文。
  3. mock 模式为了离线测试/历史兼容不要求 runtime 身份；不要把 mock 结果与 live 结果混用（`is_mock_mode` 在 key 中，二者不会互命中）。
  4. L2 复用只保证"审阅输入与声明版本相同则复用旧 PASS"；QA 漏报跨任务回归、验收标准本身遗漏需求等评审正确性问题仍在，不能把"有复用"说成"评审绝不漏检"。
  5. 本分支仅验证单元/联合虚拟/相关回归，不调用真实外部 QA/LLM；真实服务端版本探测、模型修订查询与部署侧联动仍是后续集成工作。

### 17.3 第二层 + 第三层联合虚拟测试

- 新增 `tests/test_v64_joint_virtual.py`（2 项，已通过 `.team/test_v64_joint.log`: `Ran 2 tests in 15.302s` → `OK`）：
  1. `TestL2ReviewReuseUnit.test_unchanged_pass_reused_changed_artifact_reruns`：fake QA 首轮 2 次调用；第二轮输入不变 → 0 次调用、两报告 `reused=True`、`reused_task_ids` 覆盖两兄弟；只修改 NAR-001 产物 sha → 第三轮只重审 NAR-001，SYS-001 仍复用。
  2. `TestL2L3JointVirtualFlow.test_partial_failure_redispatch_reuses_approved_siblings`：真实 `StandaloneExecutionRuntime(force_mock=True, integration_owner="orchestrator", execution_http_bridge=True)` + 真实 `ExecutionHTTPServer`（本地随机端口）+ `OrchestratorEngine(force_mock=True, integration_owner="orchestrator", execution_url=...)` 走 HTTP 协议；**L2 用 fake QA、L3 产物用 `MockWorker`，不调用真实外部模型/网络**。流程：bootstrap → `TG-GDD-M01` 首次 4 个 L2 调用，ART-001 判 FAIL → 真实 E8 返回 `TECH_REJECTED`，evidence `failed_task_ids=["ART-001"]` → 编排层重派 → L3 快照 `ART-001=QUEUED artifact=True`，`AUD-001/NAR-001/SYS-001=APPROVED artifact=True` → 重做 autorun 步骤只有 `claim/submit/approve:ART-001` + `candidate/deliver`（5 步，首轮 14 步） → 第二轮 QA 调用仅 `ART-001`，`AUD/NAR/SYS` 的 `reused=True`、`reused_task_ids` 匹配 → E8 `TECH_ACCEPTED` → G2 抽检 `approve_spot_check` 放行 → `MILESTONE_ACTIVE`，TOTAL 5.2s。
- 新增 `tests/test_v64_l3_retry.py`（6 项，全部通过）：Producer 默认 3 次/TotalQA 默认 2 次；指数退避封顶；HTTP 429 后成功且 `backoff=0` 时零等待；`Retry-After` 驱动等待；持续 429 耗尽抛出 `ERR_EXEC_AI_PROVIDER`；transport timeout/connection 重试后恢复。
- 新增 `tests/test_v64_l3_selective_rework.py`（5 项，全部通过）：保留 `APPROVED` 兄弟与 `versions`、只重置 scope + 下游闭包；从旧 E8 evidence 推导 scope；无可信 scope 保留旧整组重置；指令 ids 全不认识时不部分保留；显式指令优先于旧证据。
- 目标回归：见 17.5 的实测日志（含 `tests.test_l2_l3_model_resilience`、`test_mock_e2e_flow`、`test_contract_parity_and_rework`、`test_l3_review_rework`、`test_e8_harness_refresh`、`test_e8_smoke_scope`、`test_l2_control_emitted_by`、`test_restore_version`、`test_fix412_g2`、`test_execution_ai` 等，共 110 项）。
- R-04 补丁新增 `tests/test_v64_r04_l2_cache.py`（17 项，全部通过；`.team_r04_test.log` → `Ran 17 tests in 12.259s` / `OK`）：按单维度覆盖提示词/规则版本及规则实现变化、有效模型/运行时版本/部署标识变化、配置不变但实际 fallback 路由变化、验收条目/canon/ADR/任务 guidance 上下文变化、产物/L1/extra 变化、旧 FAIL/ERROR/缺失来源、18 种审计/来源/版本篡改、无 runtime 身份的保守策略与两侧 opt-in、mock 模式、凭据不泄露、完整审计字段，以及 L2 逐任务命中与 L3 可信子集/legacy 整组重置的区分。为满足 R-04 的 live 复用显式 runtime 绑定，`tests/test_v64_joint_virtual.py` 中 fake QA 复用场景的 `qa_config` 补充了 `qa_runtime_version`/`qa_deployment_id`/`effective_model`（`fake-qa` 与桩返回模型一致），原断言未放宽。
- 仍未验证：真实外部 QA/LLM、真实 L3 模型在 429/超时下的端到端重派、真实构建/浏览器游戏验收；本轮"联合虚拟测试"限定为真实 L2 状态机 + 真实 L3 运行时/HTTP 协议 + mock 模型产物与 fake QA 的本地闭环。

### 17.4 本轮后仍存在的雷点/残余（如实声明，不视为已解决）

1. **雷点 2 的跨组自动推进未闭环**：`_autorun_group_impl` 仍一次只驱动一个组；需要由调用方对下一个就绪组再次调用。L2 milestone 自动批准/人工门保留（`e843e4c` 的自动审批是显式开关，默认关闭、有审计）；未新增"连续跑完多个就绪组 + 失败熔断"的编排循环。属第三层控制面；本版不宣称全自动推进已修完。可在下一次用清晰接口 `autorun_next_ready_groups(...)` 实现并配并发/幂等测试。
2. **雷点 4 垂直切片未实现**：无 `pilot_profile`/最小可玩闭环切片计划、无切片退出标准；仍按阶段与模块铺开，只是联调更早被模块契约/跨模块 XINTEG 约束。属第二层规划 + 第三层交付契约，需要独立设计，不做"伪切片"。
3. **任务内快速修复（P0-3）未实现**：L3 失败后仍是重新 claim 整份生成，无"同会话按失败清单局部修复"回炉；要降低单任务成本需要执行层新增修复回合协议与验收。
4. **L2 QA 失败归因粒度依赖模型输出**：L3 已消费 `failed_task_ids`；若 QA 只给组级失败/无法定位任务，`_failure_rework_task_ids` 仍回退整组（安全优先）。QA 漏报跨任务回归仍是风险，不能把"有复用"说成"评审绝不漏检"。提示词/规则版本/任务上下文/声明路由与来源审计已在 R-04 纳入 `review_key` 与 `review_audit`（见 17.2.5）；残余边界（服务端实际模型修订无法自动感知、同部署下静默换权/别名漂移需发布流程更新版本标识、无显式 runtime 身份时默认保守失效）同样见 17.2.5 末条。
5. **真实模型路径未验**：本轮不调用外部 API；真实 429 是否带 `Retry-After`、真实模型是否遵守契约、真实游戏构建/运行，均需在真实环境补跑。

### 17.5 验证记录与提交（提交前核对）

- 基线：`e843e4c`（`origin/new-SE`）；本轮相对基线的净改动为：
  - 第三层：`execution_plane/service.py`（选择性返工消费指令 + `rework_scope`）、`execution_plane/ai.py`（退避）、`execution_plane/total_store.py`（SQLite 关闭）；
  - 第二层：`orchestrator/e8_receiver.py`（L2 复验复用）、`orchestrator/engine.py`（上轮报告传递）；
  - 测试：新增 `tests/test_v64_joint_virtual.py`（2）、`tests/test_v64_l3_retry.py`（6）、`tests/test_v64_l3_selective_rework.py`（5），修改 `tests/test_fix412_g2.py`、`tests/test_l2_l3_model_resilience.py`、`tests/test_restore_version.py`；
  - 文档：本节。
- 目标回归（110 项，`tests.test_v64_joint_virtual tests.test_v64_l3_retry tests.test_v64_l3_selective_rework tests.test_v63_selective_rework tests.test_l2_l3_model_resilience tests.test_mock_e2e_flow tests.test_contract_parity_and_rework tests.test_l3_review_rework tests.test_e8_harness_refresh tests.test_e8_smoke_scope tests.test_l2_control_emitted_by tests.test_restore_version tests.test_fix412_g2 tests.test_execution_ai`）：最终 `.team/regression_v64_targeted3.log` → `Ran 110 tests in 143.203s` → **`OK`、`EXIT=0`**（0 failure / 0 error，含此前两个夹具问题修复后的回归）。此前一轮 `.team/regression_v64_targeted2.log` 中仅有 `test_l3_autorun_isolates_item_failure_and_retries_recoverably` 在整套顺序运行时报一次 `OperationalError`（数据库锁竞争），单跑与最终整套复跑均通过；`total_store` 的 SQLite 显式关闭 + 最终整套复跑通过，说明该瞬时锁竞争已消除，但 Windows 下仍有同类句柄风险，若后续全量再出现将按基线对照归类。
- 全量回归（`7059c12` 树，`python -m unittest discover -s tests -p "test_*.py" -v`）：`.team/full_test_v64_final.log` → `Ran 645 tests in 1183.930s` → **`FAILED (failures=6, errors=2, skipped=7)`、`EXIT=1`**。**不是全绿**，8 个异常用例为：`test_autorun_parallel` 2 项（`test_real_service_parallel_dependency_and_discipline_gating`、`test_real_service_workers_one_is_serial`，旧用例在 `integration_owner=execution` 默认值下遇到 live 模式 mock total_qa 的 `TOTAL_QA_CONFIG_UNAVAILABLE`）；`test_model_pool.TestL3Migration` 3 项（`test_l3_export_round_trips_through_real_roster_schema`、`test_l3_mock_roundtrip`、`test_real_l3_roster_roundtrip`，契约/roster 字段不一致）；`test_write_scope_guard` 1 项（`test_all_in_scope_batch_still_materializes`，Windows 反斜杠路径断言）；`test_total_merger` 2 项 ERROR（`test_tampered_artifact_rejected_and_adjudicated_to_item`、`test_deliver_receive_keep_total_events_local`，teardown 的 `WinError 32`，临时 `execution.sqlite3` 仍被其他连接占用）。**基线对照**：在干净 `e843e4c` worktree 单跑同 8 个用例（`.team/baseline_full_fail_check.log`）→ `Ran 8 tests in 25.769s`、`FAILED (failures=4, errors=6)`，**同一组 8 个用例全部在基线也失败**；本树把它们收敛为 `failures=6, errors=2`（2 个 autorun_parallel 用例不再同时抛 teardown error），没有新增失败用例。以上 4 类问题均非本轮改动引入，属于基线 e843e4c 的旧测试适配/Windows 句柄/契约层字段问题；本轮不扩大范围改它们，也不以此宣称全量通过。
- 联合测试探针：`.team/probe_joint_v3.log`（EXIT=0）记录了与正式测试相同的首轮/重派快照、QA 调用计数与 `reused` 标志；正式断言以 `tests/test_v64_joint_virtual.py` 为准。
- 分支与提交：`new-SE` 基于 `e843e4c`；代码/测试/文档提交 **`7059c12`**，随后一个只改本节的 docs 提交回填全量结果；只 `git push origin HEAD:new-SE`，不合并 `main`、不合其他分支，不 force push；`.team/` 与 `汇报材料/` 不入库。
- **R-04 补丁（独立 worktree/分支 `fix/r04-l2-cache`，基线 `48f94df`）**：
  - 文件范围：`orchestrator/e8_receiver.py`、`se_contracts/level2_qa.py`、`tests/test_v64_r04_l2_cache.py`（新增）、`tests/test_v64_joint_virtual.py`（仅补充 live 复用所需显式 runtime 配置）、本设计文档；**未改** `orchestrator/engine.py`，未触碰 R-01/R-02/R-03 文件；不 push、不合并。
  - 目标测试：`python -m unittest tests.test_v64_r04_l2_cache -v` → `.team_r04_test.log`：`Ran 17 tests in 12.259s` / `OK` / `EXIT=0`；`tests.test_v64_joint_virtual`（含 `TestL2ReviewReuseUnit` 与真实 HTTP 联合虚拟流程）在回归中通过。
  - 相关回归：`tests.test_v64_joint_virtual tests.test_e8_harness_refresh tests.test_e8_smoke_scope tests.test_l2_l3_model_resilience tests.test_l3_review_rework tests.test_v64_l3_selective_rework` → `.team_r04_regression.log` 首轮 45 项中 44 项通过，唯一失败为 `TestL3ModelResilience.test_l3_autorun_isolates_item_failure_and_retries_recoverably` 瞬时 `OperationalError: database is locked`（SQLite 并发锁，非 R-04 断言/代码路径），单独重跑 → `.team_r04_retry.log`：`Ran 1 test in 1.902s` / `OK` / `EXIT=0`；`tests.test_orchestrator_execution_bridge tests.test_orchestrator_v1 tests.test_v64_l3_retry tests.test_l2_control_emitted_by tests.test_review_excerpt_feedback` → `.team_r04_regression2.log`：`Ran 37 tests in 43.338s` / `OK` / `EXIT=0`。仓库不存在 `tests/test_v64_l2_review_reuse.py`，对应旧覆盖位于 `tests/test_v64_joint_virtual.py::TestL2ReviewReuseUnit`。
  - 提交：本分支 R-04 提交以 `git log -1 --format=%H` 为准（提交信息：`fix(r04): bind L2 QA reuse to prompt/rules/context/runtime versions and audit sources`）；前序 17.5 的 110 项/645 项记录属于 `e843e4c`→`7059c12` 的 v6.4 初版历史，不是 R-04 分支的全量结论；R-04 未跑完整全量套件。

### 17.6 R-05 生产验收缺口证据补录（v6.5，2026-12-18，分支 `fix/r05-production-evidence`，基线 `48f94df`）

> 范围声明：本节只把「可控 HTTP 故障」从替换 opener / 注入 `HTTPError` 升级为真实回环 HTTP 端点 + 真实 `urllib` 调用路径；供应商 canary 是经本机 magpie 网关的 2 次极小真实模型请求；构建与浏览器冒烟跑的是主工作区历史生成产物（E8 bootstrap 骨架），不是 R-02 垂直切片、也不是本分支产物。真实供应商 429、拟发布 owner/roster 下的完整生产任务、独立 L2 QA 模型判定、人工可玩性仍未验证，**R-05 不宣称全量关闭**。

#### 17.6.1 HTTP-date 支持与真实回环故障契约

- `execution_plane/ai.py` 的 `_parse_retry_after` 现在同时接受 RFC 9110 的 delta-seconds 与 HTTP-date：数字按原值；HTTP-date 用 `email.utils.parsedate_to_datetime` 解析后换算为相对 `time.time()` 的剩余秒数（无时区按 UTC），过去时间返回 `0.0`（即「立即重试」，最终等待仍为本地退避）；负数/NaN/inf、非法日期、缺失头返回 `None`，由 `_retry_delay_seconds` 回退本地指数退避。**该实现取代 §17.2.2 中「HTTP-date 未解析（只认数字秒）」的旧限制说明**，旧文保留为 v6.4 历史记录。
- 等待公式不变：`delay = min(cap, base * 2**(attempt-1))`；`retry_after is not None` 时 `delay = max(delay, min(retry_after, MAX_RETRY_AFTER_SECONDS=120))`。因此数字 `0` 与过去的 HTTP-date 都表示「不额外等待」，实际仍保留本地退避；超过 120s 的 `Retry-After` 被截到 120s。429/5xx/timeout/connection 的重试分类、`max_attempts` 预算、错误码映射未改。
- 新增 `tests/test_v65_http_fault_contract.py`（10 项）：`ThreadingHTTPServer` 在 `127.0.0.1:0` 起真实 HTTP 端点，记录每次 POST 的到达时刻、状态码、`Retry-After`、`Authorization` 有无与模型名；**不替换 `urllib` opener、不 patch `time.sleep`**，走 `Calls`/`Producer`/`Model` 的真实请求路径，只用很小的 `retry_backoff_sec` 配置控制耗时。实际等待由端点相邻请求的 `arrived_monotonic` 间隔与客户端 `elapsed` 共同断言。

| 场景（端点脚本 → 期望） | 实际请求 | 关键观测（场景总耗时见 `.team/r05_http_fault_evidence.json`） |
| --- | --- | --- |
| 429 `Retry-After: 1` → 200 | 2 次（429, 200） | `calls.count=2`；请求间隔 ≥0.85s、<3s；200 响应 usage 计入 `calls.cost>0`；总耗时 1.038s |
| 503 → 200 | 2 次（503, 200） | 本地退避 0.25s，间隔 ≥0.2s、<1.5s；总耗时 0.2947s |
| 真实读超时（端点挂 1.5s，`timeout_sec=1`）→ 200 | 2 次 | 首次真实 socket 超时，间隔 ≥1.05s、<3.5s；总耗时 1.1431s |
| 对端无响应断开 → 200 | 2 次 | 首次 `response_status=null`、`scripted=disconnect_without_response`；间隔 ≥0.07s；总耗时 0.1385s |
| 429 `Retry-After: <未来 HTTP-date>` → 200 | 2 次（429, 200） | 间隔 ≥ 剩余秒数−0.25 且 < 剩余秒数+1.0（不叠加本地退避）；总耗时 1.2572s |
| 429 `Retry-After: not-a-date` → 200 | 2 次 | 非法头降级为本地退避 0.2s（间隔 0.15–1.2s）；总耗时 0.2331s |
| 429 `Retry-After: <过去 60s 的 HTTP-date>` → 200 | 2 次 | 过去日期视为立即重试，只等本地退避 0.2s（间隔 0.15–1.2s）；总耗时 0.2368s |
| 耗尽：429(`Retry-After: 1`) / 503 / 500 | 3 次 | 抛 `OrchestratorError(ERR_EXEC_AI_PROVIDER)`，`details.reason=http_error`、`upstream_status=500`、`attempts=3`、`model=r05-loopback`；间隔 ≥0.85s 与 ≥0.18s；再等 0.35s 仍无第 4 次请求；总耗时 1.2406s |
| 耗尽：两次真实超时（`max_attempts=2`） | 2 次 | 抛 `ERR_EXEC_AI_PROVIDER`、`timeout`，无第 3 次请求；总耗时 2.0839s |
| `_parse_retry_after` 单元矩阵 | 0 次 | 数字、未来/过去 HTTP-date、非法串、负数、NaN、inf、缺失头与 120s 上限 |

- 复跑命令与结果（worktree 根目录，Python 3.14.7）：
  - `python -B -W error::ResourceWarning -m unittest tests.test_v65_http_fault_contract -v`（并设 `R05_HTTP_EVIDENCE_JSON=.team/r05_http_fault_evidence.json`）→ `Ran 10 tests in 8.428s`、**OK、EXIT=0**（`.team/r05_test_v65_final.log`，9 个 HTTP 场景原始记录 `.team/r05_http_fault_evidence.json`）。
  - 回归 `python -B -m unittest tests.test_v64_l3_retry tests.test_execution_ai -v` → `Ran 26 tests in 16.086s`、**OK、EXIT=0**（`.team/r05_regression_v64_v65.log`）。
- 边界：以上 429/5xx/timeout/断开均为**替身端点**产生的可控故障；未观察到供应商真实 429/5xx，也未触发真实网络超时。

#### 17.6.2 真实模型 canary（有限范围，2 次请求）

- 环境：`orchestrator_runtime.yaml`（sha256 `eb4b5b6470360528fb62dff8240b4b313b962e0e48d167a25d11520f55e87075`）配置 `qa_verifier` 主模型 `auto/deepseek-v4-pro`、备选 `auto/deepseek-v4.1-flash`，`dag_architect` 为 `auto/glm-5.4`；`api_base=http://127.0.0.1:3425/v1`（本机 magpie 回环网关），`api_key_env=MAGPIE_API_KEY`，YAML 内无 key、环境变量 `MAGPIE_API_KEY`/`OPENAI_API_KEY` 均未设置（回环网关无需密钥，Authorization 头不落盘；未输出/提交任何密钥）。网关 `/v1/models` HTTP 200、21 个模型；canary 取 `qa_verifier` 的备选模型 `auto/deepseek-v4.1-flash`（列表价最低）。代码版本：分支基线 `48f94df` + 工作树修改，`execution_plane/ai.py` sha256 `9d0fdc821a400ffa4691dfac9180b2fc91e9ceec75a004415cff8bf047960297`、测试文件 sha256 `ffb242961ddc8da4703c772a991b41b9728b0c0649476b02f1d9df37d9cd9db8`（与提交内容一致）。
- 运行方式：工作树外 `.team/r05_canary.py` 通过真实 `Model`/`Calls` 调用 `POST http://127.0.0.1:3425/v1/chat/completions`，单请求、`max_attempts=1`、`reasoning_effort=none`、超时 60s、单次预算上限 $0.001；**不经过完整 owner/roster 生产任务，不调用 QA 模型**。
- 记录：

| # | 形态 / max_tokens | HTTP | 脱敏请求 ID | 网关模型头 / 响应 model | 延迟（首响应 / 调用） | 结果与用量 | 费用 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 流式 SSE（网关默认）/ 64 | 200 | `4fb9323ce5a2c5b4cc7d5a7ea57ef178` | `workbuddy/deepseek-v4.1-flash` / 未捕获 | 5.6566s / 5.7982s | 解析出 `{"canary":"R05_OK","n":1}`；SSE 旁路未抓原始 usage，`calls.cost=1.8e-05`（本地价表） | 无 usage 行 |
| 2 | 非流式（`SE_EXEC_AI_STREAM=0`）/ 32 | 200 | `b5e487901b6be94f0f01f0bd145b95cc`（响应 id `chatcmpl-b5e487901b6be94f0f01f0bd145b95cc`） | `workbuddy/deepseek-v4.1-flash` / `group/auto-deepseek-v4-1-flash` | 2.4447s / 2.445s | 内容 `{"canary":"R05_OK","n":1,"nonce":"7d30a8f2741b"}`、`finish_reason=stop`；usage prompt 70 / completion 26 / total 96、reasoning 0；`calls.cost=2.6e-05` | 网关列表价估算 2.61e-05 USD |

- 合计 2 次真实请求、输出预算 64+32 tokens；本地价表合计 4.4e-05 USD，可归属的按量费用 2.61e-05 USD（第 1 次 usage 未捕获）。第 2 次为补齐 usage/费用证据的极小补充请求；两次均 HTTP 200、无重试、无主备切换（`fallback_invoked=false`、`last_used_fallback=false`）。
- 证据：`.team/r05_real_canary_evidence.json`、`.team/r05_real_canary_evidence_nonstream.json`、日志 `.team/r05_real_canary*.log`、脚本 `.team/r05_canary.py`。独立 QA：**没有**调用独立 L2 QA 模型；仅由 `.team/r05_canary_qa.py` 对已记录证据做确定性校验（78 项检查全部通过、`verdict=PASS`，见 `.team/r05_canary_qa_report.json` / `.team/r05_canary_qa.log`），并明确标注 `NOT an L2 QA model verdict`。canary「产物」仅为 JSON 回复，不是完整任务产物。
- 未覆盖：主模型 `auto/deepseek-v4-pro` / `auto/glm-5.4` 未调用，主→备容灾未验证；真实供应商 429/5xx/超时未出现；无法从响应头确认真实权重版本（仅见 `workbuddy/deepseek-v4.1-flash` 与 `group/auto-deepseek-v4-1-flash` 别名）。

#### 17.6.3 真实构建/运行命令（历史生成产物，非本分支产物）

- 构建对象：主工作区 `workspace/proj-546523/game`（`lighthouse-watch-game`，web-canvas-ts：TypeScript + Canvas2D；workspace 仓库 HEAD `3013fe1`、工作树干净；24 个源文件，源树 sha256 `0eccf711fac8fe8ae87062e07f1ed2e6716e432ab6a764a30cfbee1ff9762fad`）。该目录被主仓 `.gitignore` 忽略，是历史 E8 bootstrap 产物（12-17），**不是本分支 `48f94df` 的构建结果，也不是尚未产出的 R-02 垂直切片**（`wt-r02` 仍在基线 `48f94df`）。本仓库内没有可构建的 `game/` 工程。
- 可重复探针（`.team/r05_build_probe.ps1`，只读源、在 `.team/r05_build_probe/game` 临时副本内操作；先删除副本 `dist/` 证明从源码重建）：Node v24.15.0 / npm 12.0.2。

| 命令（副本 `game/` 内） | 退出码 | 耗时 | 关键输出/产物 |
| --- | --- | --- | --- |
| `npm run build`（`tsc -p tsconfig.json`） | 0 | 1.107s | 新生成 `dist/` 12 个文件，含 `dist/main.js` 6742B、`dist/modules/engine.js` 12323B 与 `.d.ts`/`.map` |
| `npm test`（`node --test tests/replay.test.mjs`） | 0 | 0.870s | 5/5 通过（契约 16 状态/12 事件/3 输入；确定性五回合+黎明三键回放至 VICTORY；幽灵船绿灯；灯温 100 熔断；存读档回环） |
| `node tools/saveload_check.mjs` | 0 | 0.090s | `{"ok":true,"turn":2,"phase":"TURN_ACTIVE"}` |
| `node tools/perf_probe.mjs` | 0 | 0.090s | `{"ok":true,"ticks":600,"elapsedMs":1.605}` |
| `node tools/render_preview.mjs` | 0 | 0.082s | `{"ok":true,"target":"index.html",...,"size":"1280x720"}`（仅目标存在性检查） |
| `node tools/scenario_replay.mjs tests/scenarios/sys-001/index.yaml` | 0 | 0.086s | **非通过**：输出 `{"passed":false,...,"errors":["无法解析场景 JSON: ..."]}`；存档的 6 份 QA bundle 是 `scenario_bundle/v1` YAML，而该 CLI 读 `scenario/v1` JSON，且 `passed:false` 时进程仍退出 0（工具自身缺陷，未改）。这些 bundle 未被执行验证 |

- 证据：`.team/r05_build_evidence.json`（含源文件哈希、逐命令输出、dist 清单与退出码）、`.team/r05_build_logs/*.log`、`.team/r05_build_probe.ps1`。构建产物为未跟踪临时副本，未提交。

#### 17.6.4 自动化浏览器冒烟（非人工可玩性验收）

- 在 `.team/r05_build_probe/game` 上用 `python -m http.server 8765 --bind 127.0.0.1` 静态托管，Chrome 158.0.8127.108 headless 通过 CDP 打开 `http://127.0.0.1:8765/index.html`；用 `Input.dispatchMouseEvent` 在按钮中心做**真实鼠标点击**（每次点击前 `elementFromPoint` 命中按钮），不是 `element.click()`；脚本 `.team/r05_browser_smoke.mjs`，证据 `.team/r05_browser_smoke_evidence.json`。
- 实际点击序列（9 次）：鸣笛→绿灯→红灯→红灯→鸣笛→绿灯→红灯→（黎明）鸣笛→绿灯。HUD 轨迹：`1/6 TURN_ACTIVE` → `2/6` → `3/6` → `4/6` → `5/6` → `6/6 DAWN_REVIEW`（日志 `EVT_LATE_TELEGRAM_REVEALED (T6)`，按钮改标「体面封存/自曝误判」）→ `EVT_FOGHORN_ECHO_TRIGGERED (T6)` → `6/6 VICTORY`（`EVT_RUN_TERMINATED (T6)`，灯油 37 / 灯温 57 / 港口安全 100 / ↑ HIGH · 24）；12 项自动检查全部通过。
- 网络：`index.html`、`dist/main.js`、`dist/generated/contracts.js`、`dist/modules/engine.js`、`dist/generated/data_schema.js` 均 200；仅 `favicon.ico` 404（`index.html` 未声明 icon，纯外观）。无 JS 异常/未处理 rejection；控制台仅上述 favicon 404 与本探针 `getImageData` 像素采样诱发的 Canvas2D `willReadFrequently` 警告。
- 截图：`.team/r05_browser_shots/00_initial.png`、`07_dawn_review.png`、`09_victory.png`；服务/浏览器日志 `.team/r05_browser_server.log`、`.team/r05_browser_chrome.log`。
- 观察（未修，非 R-05 范围）：VICTORY 后三个按钮仍 `disabled=false` 且标签回到放行/拦停/鸣笛文案（只有 DAWN_REVIEW 显示封存/自曝），可能被继续点击；历史产物中的小体验缺口。
- 这是**自动化的规则/DOM/Canvas 冒烟**，不等于人工试玩判定；人工可玩性仍未验收。

#### 17.6.5 仍未验证与结论边界

1. **真实供应商 429**：未触发、未观察，canary 均为 200；若验收硬性要求供应商侧受控事件/可归属响应，仍缺该项证据。
2. **真实生产任务与主备容灾**：未在拟发布 owner/roster 下运行完整任务（如历史真实建图），canary 仅直调备选小模型 2 次；主模型 `auto/deepseek-v4-pro`/`auto/glm-5.4` 与 fallback 切换未验。
3. **独立 QA**：未调用独立 L2 QA 模型；仅有确定性脚本校验（78 项通过）与自动化浏览器断言。
4. **目标发布构建**：只构建了主工作区历史 E8 产物；本分支无游戏源码，R-02 垂直切片尚未产出，不能把本次构建当作最终交付包验收。
5. **人工可玩性**：未进行；仅自动 headless Chrome 鼠标点击至 VICTORY。
6. **QA bundle 执行**：`tests/scenarios/sys-*/index.yaml`（6 份）未能由 `tools/scenario_replay.mjs` 执行（schema 不匹配且非零失败被吞为 exit 0）；仅 `tests/replay.test.mjs` 的 5 项规则级回放通过。

**结论**：可控 HTTP 故障语义（含 HTTP-date）已由真实回环端点的 10 项测试闭环；真实模型小请求、历史产物真实构建与自动浏览器冒烟各留有原始证据；但真实 429、完整生产任务/独立 QA、目标构建与人工可玩性仍属未验证，R-05 不能标记为全部通过。

## 18. R-03 受限任务内修复回合（repair turn，分支 `fix/r03-repair-round`，基线 `48f94df`）

> 本节关闭 17.4 第 3 项“任务内快速修复（P0-3）未实现”。改动只涉及执行层（第三层）；L2 编排、前端、契约 schema 未改。

### 18.1 目标与显式配置

- 目标：质量失败（L1 / FILE.MANIFEST / 联调静态门 / `AI.REVIEW.v1`）后，尽量在**同一任务、同一次 `_produce`、同一任务上下文**内只修复定位到的授权文件，不整份重生成；其余文件条目与 sha256 原样保留；修复后重跑 L1 与 AI.REVIEW 复审。无法安全局部修复时给出确定停因，并升级为下一轮同任务整份重生成。
- 显式配置：运行时配置 JSON 的 `execution_repair` 对象（`execution_plane/server.py` 构造 `ExecutionService(repair_policy=config.get("execution_repair"))`，启动时归一化；改配置需重建运行时）。**缺省关闭**，未配置或 `enabled: false` 时 `_produce` 行为与基线一致（无 `repair` 字段、无 `REPAIR.PATCH.v1` 检查、无 `repair_round` 事件）。
  | 键 | 类型/范围 | 默认 | 含义 |
  |---|---|---|---|
  | `enabled` | bool | `false` | 是否启用受限修复回合 |
  | `max_rounds` | int 0..5 | `1` | 单次 `_produce` 最多修复轮次；0 表示首次失败即停因升级 |
  | `max_files` | int 1..20 | `8` | 单轮最多授权/接受的补丁文件数（分配到的授权文件超限即 `scope_too_large`） |
  | `max_patch_chars` | int 256..500000 | `60000` | 单轮补丁总字符数上限（文本按字符、二进制按字节） |
  | `max_calls` | int 0..100 | `0` | 单次 `_produce` 逻辑模型调用上限；0 自动取 `2*(1+max_rounds)`（生产+审校 + 每轮修复+复审） |
- 非法类型、未知键、越界值在构造期 `ValueError` fail fast（不静默禁用）。仅当生产者是真实模型（`agent.adapter != "mock"`）、`item` 非派生（非 landing 项）且策略启用时进入修复；mock 生产者/派生项即使有 FAIL 也不修复，审计 `outcome="not_applicable"`。

### 18.2 流程（`execution_plane/service.py::_produce` + `execution_plane/repair.py`）

1. 首轮生产后按既有顺序跑 L1 → FILE.MANIFEST →（联调）INTEG.RUNTIME.STATIC →（有 reviewer 且前序全过）AI.REVIEW；全过则 `outcome="not_needed"`，不产生修复调用。
2. 有 FAIL 且启用修复 → 进入 `while` 修复回合（每轮）：
   - **失败面定位** `repair.localize_repair_scope(files, checks, acceptance_criteria, max_files)`：只扫描 FAIL 检查的 `detail` / 失败面字段（`failed_checks`、`manual_required`、`violations`、`errors`、`issues`、`hash_mismatches` 等），绝不扫描全量 `changed_files` 或通过项；按已知基文件整路径或“全局唯一 basename”匹配。任一 FAIL 无法定位到基文件 → `not_localized`；定位文件数 > `max_files` → `scope_too_large`；定位到基版本不存在的新文件不会授权。验收条款按 AC id（≥3 字符）或归一化全文命中失败文本；无命中则如实把该任务全部条款列入并标 `acceptance_criteria_source="all"`（`matched`/`none` 同理）。
   - **调用前预算判定** `repair.repair_budget_stop`：同时核对策略 `max_calls`（逻辑调用：首次生产 1 + 每次真实审校 1 + 修复 1 + 复审 1）、会话 `calls_cap`、单次 `per_attempt_call_cap`；实际调用数优先取 `Calls.count` 增量（含 HTTP 重试），测试假对象无计数时按逻辑调用计。下一轮“修复+复审”放不下 → `budget_exceeded`，不发起调用。
   - **修复调用**：`calls.call(agent, REPAIR_INSTRUCTIONS, repair_input)`。`repair_input` 含：任务上下文（去掉 `previous_feedback`，避免旧整份反馈误导）、`attempt`、`repair_round`、`base_artifact_sha256`（当前已验证版本摘要 `stable_json_sha256({path: sha256})`）、`write_scope`、`failed_checks`、`acceptance_criteria`、`authorized_files`（每个授权文件的 path/sha256/bytes + 完整当前内容：文本 `content`、二进制 `base64`；只读取当前基版本）、`preserved_files`（其余文件 path/sha256）；**不发送未授权文件内容**。
   - **严格补丁校验/应用** `ai.apply_repair_patch(result, base_files, base_artifact_sha256=…, authorized_files=…, write_scope=…, max_patch_chars=…, max_files=…)`（纯函数，不写盘、不改入参）。返回 JSON 契约：`{"base_artifact_sha256":"<回显>","patches":[{"path":"<授权 path>","base_sha256":"<回显基文件 sha>","content":"<完整新全文>"}（二进制改用 base64）],"reason":"<原因>"}`。任一违规**整批拒绝、不部分应用**：结构/空补丁/重复路径/路径非法/未授权/不在基版本 → `out_of_scope` 或 `invalid_patch`；基版本总摘要或单文件基摘要不符 → `base_mismatch`；补丁数超 `max_files` → `scope_too_large`；总字符超限 → `patch_too_large`；未实际改变任何文件 → `invalid_patch`。通过后仅替换被改文件（重算 sha256，条目用 `artifact_file(path, new_sha, raw)`），未改文件沿用原条目/摘要；`changed_files` 记 `{path, base_sha256, new_sha256, chars}`，`preserved_files` 记所有未变文件摘要，重算 `artifact_sha256`。
   - **复审**：在全新一次性沙箱写回候选文件（同 `materialize` 口径），重跑 L1（`run_level1_checks_guarded(..., is_mock_mode=False)`）→ FILE.MANIFEST →（联调）INTEG 静态门 → 前序全过时再跑 AI.REVIEW（新摘录、新 `artifact_sha256`、新 `checks`）；SYS 任务会按既有确定性方式补写独立验收场景索引，避免修复沙箱缺场景误报。通过后追加 `REPAIR.PATCH.v1` PASS。
   - 复审仍 FAIL 且还有轮次 → 以新失败面继续定位下一轮（授权范围重新计算）；轮次耗尽仍 FAIL → `repair_limit_reached`。
3. **确定停因 / 升级路径**：停因集合 `not_localized` / `scope_too_large` / `budget_exceeded` / `base_mismatch` / `out_of_scope` / `invalid_patch` / `patch_too_large` / `repair_limit_reached`。任一停因 → `outcome="escalated"`、`escalation={"mode":"full_regeneration_next_round","stop_reason":…,"detail":…}`，失败版本照常落库并在 `checks` 追加 `REPAIR.PATCH.v1` FAIL（detail/evidence 带停因、各轮审计与 `failed_checks`），下一轮 claim 走既有 `previous_feedback` 在同一任务上整份重生成；不会把局部半成品标 PASS，也不新增自动派发。未失败即 `outcome="repaired"` 并追加 `REPAIR.PATCH.v1` PASS。

### 18.3 审计与幂等

- 版本记录新增可选 `artifact["repair"]`：`enabled`、`policy`、`attempted`、`outcome`（`not_needed`/`repaired`/`escalated`/`not_applicable`）、`stop_reason`、`escalation`、`calls{initial,repair,re_reviews,total}`、`rounds[]`（每轮：`round`、`base_artifact_sha256`、`base_files`、`authorized_files`、`failed_checks`、`unmatched_checks`、`acceptance_criteria`、`acceptance_criteria_source`、`model`、`fallback_used`、`outcome`（`applied`/`rejected`）、`stop_reason`、`violations`、`detail`、`changed_files`、`preserved_files`、`artifact_sha256`、`patch_chars`、`patch_reason`、`checks` 摘要）。
- `submit` 入库同一事务发出 `repair_round` 事件（仅策略启用时）：`task_id`、`artifact_version`、`generation`、`artifact_sha256`、`outcome`、`stop_reason`、`escalation`、`authorized_files`、`changed_files`、`rounds`、`calls`，`actor="execution"`；重送同一 `submit`/`command_id` 命中幂等缓存时不再调模型、不重复计费、不重复落版本/事件。
- 兼容：`claim`/`submit` 幂等与版本管理未改；失败版本（含 `REPAIR.PATCH.v1` FAIL）与既有 `AI.REVIEW.v1` FAIL 走同一反馈路径；与选择性返工（`rework_directive`/E8 evidence 重置失败项、保留已批准兄弟）、L1 校验、`FILE.MANIFEST`、联调静态门、`model_escalation` 事件共存；修复调用同样经 `Calls` 计入用量/预算审计。
- 残余边界：授权范围由失败文本中的路径/唯一 basename 启发式定位（模型若只描述功能不写文件名则 `not_localized` 升级，宁可不修）；验收条款映射依赖 id/全文命中（否则全量列出并标注）；仅真实生产模型参与修复；基版本文件全文放入修复输入（受既有单次预算/上下文长度限制）；`max_calls` 按逻辑调用计，HTTP 重试另由 `Calls`/既有预算账本约束；不保证模型补丁语义正确——仍以复审 PASS 为准。

### 18.4 验证记录

- 新增 `tests/test_v64_l3_repair_turn.py`（38 项，`python -B -m unittest tests.test_v64_l3_repair_turn` → `Ran 38 tests in 4.914s` → `OK`）：策略归一化/默认关闭/fail fast；失败面定位（路径/唯一 basename、不匹配通过项、AC 映射、`not_localized`、`scope_too_large`、缺失新文件不授权）；`apply_repair_patch`（白名单/写域/基版本总摘要与单文件基摘要/重复路径/新增文件/超 `max_files`/超字符/未变化/多文件部分修改保留其余摘要/二进制 base64/文本 content）；预算判定（`max_calls`、`per_attempt_call_cap`、`calls_cap`、逻辑与实际计数）；`_produce` 级：启用后首次 `AI.REVIEW` 失败 → 局部修复 → 复审通过；兄弟任务不重做；越界、基版本不符、超预算、达到修复上限的确定停因与 `REPAIR.PATCH.v1` FAIL；`_item_action`/端到端（真实 `claim`/`submit` + fake `Calls`）首次失败→同任务局部修复→任务通过、兄弟 `ART-001` 未生产/未失败、重送同 submit 幂等（无新增调用/用量/版本/事件）、`repair_round` 事件审计；未配置/`enabled:false` 时不产生 `repair` 字段与事件。
- 已有相关回归（本分支实测）：`tests.test_v64_l3_selective_rework tests.test_v64_l3_retry tests.test_l3_review_rework tests.test_fix412_g4 tests.test_v64_l3_repair_turn tests.test_bootstrap_skeleton_review tests.test_review_excerpt_feedback` → `Ran 83 tests in 42.981s` → `OK`。`tests.test_autorun_parallel tests.test_fix412_g1 tests.test_fix412_g2 tests.test_fix412_g3 tests.test_l2_l3_model_resilience tests.test_contract_parity_and_rework tests.test_restore_version` → `Ran 58 tests in 93.169s`，其中 `test_autorun_parallel.TestAutorunParallelRealService` 2 项失败为基线 `48f94df` 已存在的旧问题（live 模式下 mock `total_qa` 触发 `TOTAL_QA_CONFIG_UNAVAILABLE`，已在干净基线归档单独复跑确认同样失败），其余 56 项通过。
- 回归批 C（执行层 AI/主流程/引导/远程/选择性返工/写域等）：`tests.test_execution_ai tests.test_execution_pilot tests.test_execution_remote tests.test_mock_e2e_flow tests.test_v63_selective_rework tests.test_mock_release_semantics tests.test_no_false_green tests.test_l1_robustness tests.test_program_escalation tests.test_write_scope_guard tests.test_materialize_tolerance tests.test_fix412_g1` → `Ran 108 tests in 208.201s`，1 项失败为 `test_write_scope_guard.WriteScopeGuardTests.test_all_in_scope_batch_still_materializes`（Windows 下 `landed_files()` 返回反斜杠路径与 POSIX 期望不符），已在基线 `48f94df` 归档上单跑复现同样失败，属既有平台问题；其余 107 项通过。
- 限制：全部为本地虚拟测试/fake 模型，不调用真实外部 API。

## 19. v6.5：R-01～R-06 收口、集成验证与联合虚拟测试（`new-SE`，基线 `48f94df`）

> 详细逐项报告（含证据、命令、残余边界、推送状态）见 [docs/v6.5_remediation_and_joint_verification.md](./v6.5_remediation_and_joint_verification.md)。本节为总览与验收入口。

### 19.1 收口结论

本轮从拉取时的远端 `new-SE @ 48f94df` 出发（`docs: add v6.4 remaining issues list`，历史包含 `e843e4c`）；v6.4 清单的 **R-01～R-06 六项均已完成实现、集成与验证**（R-05 的可控 HTTP 故障契约闭环，但真实外部生产项仍按未验证声明）：

| 项 | 所属层 | 实现提交（集成分支落地） | 关键验证 |
|---|---|---|---|
| R-01 跨组链式自动推进 | 第三层控制面（人工门仍保留） | `2fc2588` → `a3d4fea` | 12 项新测试；与旧 `autorun_parallel` 22 项 OK；联合套件通过 |
| R-02 垂直切片与扩面闸门 | 第二层规划 + 第三层交付/派发门 | `9b8ef33` → `b73d8bd` | 11 项新测试；90 项相关回归 OK（2 skip） |
| R-03 任务内受限修复回合 | 第三层执行 | `dbefd6a` → `9d36397` | 38 项新测试；与重试/执行回归 74 项 OK |
| R-04 L2 复验复用版本/审计绑定 | 第二层（`e8_receiver.py` + `level2_qa.py`） | `0148901` → `8f2e8c1` | 17 项新测试；相关 30 项 OK |
| R-05 HTTP-date `Retry-After` 与真实回环故障契约 | 第三层模型调用 + 跨层验证 | `1846efa` → `1bfed09` | 10 项真实回环故障测试；相关 36 项 OK；canary/构建证据见 §17.6 |
| R-06 8 个基线遗留失败 | 测试 / 契约 / 第三层夹具 | `caa8847` → `99f3367` | 8 个原失败用例修复；相关 86 项 OK；全量结果见 19.3 |

各提交已在 `new-SE` 上按顺序 cherry-pick，每条均独立复跑核心回归；未合并 `main`、未 force push。

### 19.2 第二层 × 第三层联合虚拟测试（本轮实跑）

```powershell
python -B -m unittest -v tests.test_v64_joint_virtual tests.test_decoupled_architecture `
  tests.test_integrated_features tests.test_autorun_chain tests.test_v64_l3_repair_turn
```

**`Ran 68 tests in 256.289s` → `OK`**（`.team/v65_joint_virtual.log`）。覆盖：真实 L2 状态机 + 真实 L3 HTTP 的失败子集重派/已批准兄弟保留/第二轮仅失败项重审/3 个兄弟复用/`TECH_ACCEPTED → G2 → MILESTONE_ACTIVE`；`OrchestratorHTTPServer` + `ExecutionHTTPServer` 双 HTTP 服务全生命周期（bootstrap→4 学科→G4 发布、E12 预算暂停、E8 升级 G3、`max_attempts` 人工决策、G4 当前树绑定等 12 项）；L1 完成自动启动 L2 并桥接 L3（4 项）；R-01 链式安全边界（12 项）；R-03 repair turn（38 项）。模型产物为 mock、L2 审核为 fake QA——不是真实外部 LLM 生产验收。

### 19.3 全量回归与残余边界

- 全量命令：`python -B -m unittest discover -s tests -p "test_*.py" -v`，日志 `.team/full_test_v65_final.log`；**`Ran 733 tests in 1872.478s` → `OK (skipped=7)`、`EXIT=0`**（无 FAIL/ERROR）。历史 v6.4 基线全量为 `Ran 645 tests in 1183.930s` → `FAILED (failures=6, errors=2, skipped=7)`；本轮新增 88 项测试（12+11+38+17+10）并修复原 8 个失败用例，`645+88=733`。
- **未验证/残余（不得误读为全部关闭）**：真实供应商 429/主备切换、完整生产任务与独立 L2 QA、目标发布构建、人工可玩性、`scenario_replay` 协议修复；`effective_model` 为执行层自报；R-03 repair 定位为失败文本启发式且默认关闭；R-02 旧项目/自定义模板无 `plan["pilot"]` 时退化为旧行为、G2 手动审批不在闸门内、前端 badge 未做；R-01 默认不自动审批/不自动 RESUME。详见 v6.5 报告 §六。

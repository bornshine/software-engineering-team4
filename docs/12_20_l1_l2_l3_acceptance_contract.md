# 12 月 20 日 L1→L2→L3 验收契约分层与动态调标（下一阶段任务）

- 日期：2026-12-20
- 定位：**下一阶段任务的设计约定**。本轮已落地「L1 输出内容改造」（验收意图强度标记、提示词、归一化、测试）；「L2 验收契约编译与 `acceptance_basis` 绑定」「L3 标准变更请求协议」「自主批准包络策略引擎」「发布保真摘要」为下一阶段实现项。
- 关联文档：`docs/layer1_to_orchestrator_contract.md`、`docs/orchestrator_layer_spec.md`、`docs/12_20_l2_l3_audit_remediation.md`、`docs/l3_release_hard_gate.md`

## 一、背景与问题

当前链路把 L1 的 `acceptance_criteria` 直接当成 L3 的检验标准：

- `se_contracts/context.py::build_acceptance_criteria(req_id, item.acceptance_criteria)` 把 L1 验收条目原样转成任务上下文的 `acceptance_items`（`ac_id + text`），再进入 E1 / 任务包 / L2 QA 上下文；
- `se_contracts/release_plan.py::build_acceptance_basis` 把这些逐任务 AC 与检查注册表、阈值、批准场景、组规则一起冻结成 `acceptance_basis`（v2），L3 报告与发布门都绑定它的摘要。

这带来三个结构性问题：

1. **需求文本被当成可执行标准**：L1 写的是意图与边界，L3 需要的是可观测、可复现、可裁决的验收条款；把两者直接等同，使模糊措辞、不可测条款只能靠 L3 猜或 L2 临时提示词补。
2. **没有合法的“翻译层”**：L2 不能在 L1 意图不变的前提下把标准写清楚、换成更可测的检查或调整到合理范围；任何变化都容易被看成“改需求”或“自己放宽标准”。
3. **L3 遇到标准问题只能死磕或私下绕过**：需求本身矛盾/不可实现时，缺少把问题结构化抛回 L2 的协议；也不明确什么时候才应该改 L1。

目标：

- **L1 输出需求意图与验收意图（不是 L3 检验标准）**；
- **L2 把 L1 意图编译成可执行、可追溯、版本化的验收契约**；
- **L3 只按当前契约生产与举证**，可提出标准变更请求（证据包），不能自行改标准；
- **L2 在 L1 预授权的包络内可自主调整/批准（无需人类逐次知情），但必须留痕、可审计、不得触碰硬底线**；
- **只有 L3 反复失败且证据表明确属 L1 意图矛盾/不可实现时，才通过 Delta RFC 回流修改 L1**。

## 二、三层边界与职责

| 层 | 负责 | 产出 | 不允许 |
| --- | --- | --- | --- |
| **L1 讨论层** | 需求意图、验收意图、Canon/ADR 与硬底线 | 冻结 handoff：GDD + 四张纯需求表；`acceptance_criteria` 为带强度标记的验收意图 | 不写运行命令、场景文件路径、测试脚本实现；不直接充当 L3 检验标准；不随 L3 临时改口径 |
| **L2 编排层** | 验收契约编译、场景/检查/阈值与证据规则、独立 QA、版本与调标治理 | `acceptance_contract` + 场景清单 + 检查注册表/阈值 + `acceptance_basis`（含版本、摘要、翻译溯源、变更日志） | 不静默删改/降低 L1 硬约束；不冒充人工；不放行缺覆盖的翻译；不跳过独立 QA |
| **L3 执行层** | 生产、提交证据、执行检查与场景回放 | 产物、验收报告、标准变更请求（`criteria_change_request`）与证据包 | 不修改契约/场景/检查脚本/阈值；不自批；旧契约报告不能复用为新契约证据 |

**瀑布与敏捷的分界**：L1 冻结交接包是瀑布式主干与唯一权威源（升版走 Delta RFC + 人工批准）；L2 在 L1 意图包络内做翻译与敏捷调标；L3 的反馈沿契约协议回流 L2，只有证明是 L1 意图层缺陷才上溯改 L1。

## 三、L1 输出约定（本轮已改）

保持现有四张纯需求表与 `v1.2` 字段类型不变（`acceptance_criteria: List[str]`、`extra="forbid"`），**只改内容语义与书写约定**：

1. `acceptance_criteria` 的语义明确为**「L1 验收意图原文」**：写清玩家或系统可观察到的结果、边界与反例，交给 L2 翻译成可执行验收契约，而不是直接给 L3 运行的测试标准。
2. 每条 AC 推荐结构：`[<REQ_ID>-ACn>][强度标签] 可观察结果`（可选 `[REQ_ID-ACn]` 编号前缀保持兼容，标签紧随编号之后）。
3. 强度标签只有三类：
   - `[HARD]`：不可退让的硬底线（胜负条件、状态边界、Canon/ADR、不能违背的约束）。任何层不得放宽；要改只能改 L1（Delta RFC/新 handoff 版本）。
   - `[TARGET range=min~max]`：可量化、允许在给定范围内调整的目标（时长、延迟、占比等）；`range` 是 L1 **预授权给 L2 的自主调整包络**。推荐同时显式写出初始目标与比较方向，且 **`target` 必须写在 `range` 之后**（保证兼容旧解析正则而不被静默升级为 `[HARD]`）：越小越好写 `[TARGET range=min~max target<=V]`，越大越好写 `[TARGET range=min~max target>=V]`（L1 须保证 `min <= V <= max` 与单位一致）。没有 `target<=`/`target>=` 的旧格式条目仍合法兼容，但 L2 绝不猜测初始目标（标 `auto_adjustable=false`）。没有弹性范围时写 `[TARGET]`（目标固定，只允许等价测量替换）。
   - `[ADVISORY]`：可裁剪的打磨建议；未裁剪前仍须可验证，裁剪走 L2 记录，不触碰硬底线。
4. **历史无标签 AC 按 `[HARD]` 保守兜底**：旧交接包/旧数据不改文件也仍可被解析，只是 L2 不能对未标记项自行放宽。
5. L1 AC 不写：运行命令、场景文件路径、测试脚本实现、具体检查阈值绑定、任务 ID；`acceptance_oracle` 继续写玩家可观察的客观结果。
6. 示例：
   - `[SYS-001-AC1][HARD] 连续输入边界值时数值精确钳位且不溢出，无论输入顺序。`
   - `[ART-001-AC1][TARGET range=0.5s~1.0s target<=0.5s] 四档视觉差异在 1280×720 缩略尺度下初始目标 0.5s 内（授权最宽不超过 1.0s）可肉眼区分。`
   - `[AUD-002-AC1][TARGET range=80ms~150ms target<=80ms] 警示触发时 BGM 初始目标 80ms 内（授权最宽不超过 150ms）压低。`
   - `[SYS-003-AC1][TARGET range=45fps~60fps target>=55fps] 常规场景帧率初始目标不低于 55fps（授权最低不低于 45fps）。`
   - `[SYS-001-AC2][ADVISORY] 可在状态切换瞬间加一层轻微纸纹抖动（可裁剪）。`
7. **UI 精简硬性规定（所有工种/系统/场景/文案必须遵守）**：界面与玩家可见信息只保留「玩家此刻做判断或行动必需的最小内容」，宁少勿多；同一屏同一时刻只突出一个行动焦点，能用图标/形状/短词说清就不写长句；严禁装饰性文字、设定解说堆砌、重复提示、内部术语/系统代号、占位词，以及没有来源、没有用途、玩家看不懂或用不上的「莫名其妙信息」；任何新增 HUD/弹层/提示/文案必须说明何时出现、玩家看到后要做什么、何时消失，说明不了就删除；前摇读条、关键判定与交互热区永不被浮字/批注/印章/转场或装饰遮挡；同一时间只教学一个新操作/新概念；每个界面或场景必须给出信息预算（同屏元素数、文字行数或字数上限），并把它写成可验收标准。该规则作为 L1 生成的硬约束，也会进入 L2 验收契约与 L3 独立 QA 的检查视野。

**本轮已落地的 L1 改动**：

- `deliberation/step3_tree_fill.py`：新增 `ACCEPTANCE_INTENT_RULE` 并写入系统/场景工种提示词与文案提示词；新增 `normalize_acceptance_criteria()`，在 Step 3C 归并序列化四张纯需求表时统一规整（保留 `[HARD]`/`[TARGET range=..]`/`[ADVISORY]`，缺失标签按 `[HARD]` 兜底，统一标签格式）；文案生成的验收标准也带标签。
- `deliberation/delta_rfc.py`：Delta RFC 追加的 AC 同步使用 `[HARD]` 标记。
- `deliberation/adapters/mock_adapter.py`：mock 样例覆写为带强度标签的验收意图，含 `HARD` / `TARGET range` / `ADVISORY` 三种示例。
- **UI 精简硬性规定**：`deliberation/plain_language.py` 新增 `UI_SIMPLICITY_HARD_RULE`，写入 Step 2 主策起草/合稿/评审、Step 3 各工种/场景节拍/文案提示词及文案验收标准、Step 4 体验体检提示词；`docs/layer1_to_orchestrator_contract.md`、`docs/deliberation_layer_spec.md` 同步为硬禁令。
- 测试：`tests/test_l1_acceptance_intent.py` 覆盖标签归一化、提示词约定、四表标签覆盖、体检与冻结交接包落盘。
- 文档：`docs/layer1_to_orchestrator_contract.md`、`docs/deliberation_layer_spec.md` 同步口径。

**L1 仍然不直接对接 L3 检验标准**：标签只是把「哪些可被 L2 在包络内调整、哪些不能动」写进 L1 意图；L2 必须把它编译成下一节的验收契约。

## 四、L2 接收与输出（下一阶段实现）

### 4.1 接收 L1

- 沿用 `handoff_loader` / `contract_validator` 读冻结 handoff，并记录 `handoff_version + canonical_sha256`。
- 把每条 L1 `acceptance_criteria` 解析为意图源：`source_req_id`、`source_ac_id`（优先解析 `[REQ-ACn]` 前缀，否则按序号确定性生成）、`source_text`、`strength`（HARD/TARGET/ADVISORY）、`range`（如有）。
- 未带标签的历史条目按 `HARD` 处理。

### 4.2 编译产物：验收契约 `acceptance_contract`

L2 不再把 L1 AC 原样塞进任务上下文，而是为每个 L1 需求/任务生成可执行、可追溯的验收项：

| 字段 | 说明 |
| --- | --- |
| `ac_id` | L2 生成的稳定验收项 ID |
| `source_req_id` / `source_ac_id` / `source_text` | 回指 L1 意图，禁止无源条款 |
| `observable_statement` | 翻译后的可观察验收陈述（L2 QA/L3 按它理解与举证） |
| `strength` | `HARD` / `TARGET` / `ADVISORY`，继承自 L1，不得擅自降级 |
| `range` | TARGET 的可调范围（来自 L1 `range`） |
| `check_type` | `deterministic_script` / `replay_scenario` / `qa_rubric` / `human_gate` |
| `check_ref` | 检查注册表项、阈值配置、批准场景文件路径等 |
| `evidence_required` | L3 必须提交的证据形态与摘要绑定 |
| `translation_note` | 翻译理由（测量方式、阈值来源、别名澄清） |

必须满足的确定性不变量：

- **覆盖闭合**：每条 L1 非可选 AC（HARD/TARGET，及未裁剪的 ADVISORY）至少映射到一条 `acceptance_contract` 项；不得静默丢失。
- **强度不降级**：`HARD` 只能映射为 `HARD`；`TARGET` 的 `range` 不得超过 L1 给出的范围；不得把必做项改成建议项。
- **源文可追溯**：每条契约项带 `source_text` 与 `translation_note`；验收结果可按 `source_ac_id` 回溯到 L1。
- **独立 QA 与场景审批不被绕过**：场景仍由 L2 独立 QA 编写、走现有 G2 人工 `approve_scenarios` 批准；检查注册表/阈值与场景清单纳入 `acceptance_basis` 摘要。
- **`acceptance_basis` 升级（v3）**：绑定契约版本/摘要、翻译溯源、检查注册表与阈值、批准场景、组规则、handoff 版本；计划发布与 L3 任务上下文只引用契约项（可只读附 `source_text`），不再直接以原始 L1 AC 文本作判定标准。

### 4.3 输出给 L3

- E1 授权与任务上下文携带：**当前验收契约版本/摘要 + 本任务 `acceptance_items`（含检查与证据要求）+ 只读场景原文**；L1 源文仅作为 `source_text` 只读展示，通过/不通过以当前契约为准。
- L2 独立 QA 按契约审阅；L3 最终报告、合流回执与发布门禁必须携带并校验同一 `acceptance_basis` 摘要；契约升版后旧报告不复用于新版本。

## 五、L3 反馈、动态调标与降标治理

### 5.1 L3 标准变更请求（`criteria_change_request` / CCR）

L3 遇到以下情况时只能向 L2 提 CCR，不能自行改契约、场景或重试绕过：

- 标准存在歧义/漏测，导致实现与验收理解不一致；
- 按 L1 意图实现后，某条检查不可测、误报、与引擎/环境约束冲突；
- L1 条款之间或与 Canon/ADR 矛盾，无法同时满足；
- 同一阻塞项在多次尝试/返工后仍失败，需要调整标准才能收敛。

CCR 证据包至少包含：`request_id`、任务/尝试编号、失败检查/场景 ID 与复现证据、已尝试方案与次数、受影响的 `source_req_id/source_ac_id` 与 `ac_id`、原标准文本、建议新标准、**等价或更强的替代验证方案**（只删不换默认拒绝）、不改变的 L1 不变量说明、风险与影响范围。L3 提出后任务进入等待裁决状态，不能自行按新口径通过。

### 5.2 决策分级与权限矩阵

| 类型 | 例子 | 谁批准 | 是否改 L1 |
| --- | --- | --- | --- |
| **CLARIFY / TIGHTEN** | 同义澄清、补边界、收紧检查，不改验收力度 | L2 自动处理，契约版本 +1 并留痕 | 否 |
| **EQUIVALENT_MEASUREMENT** | 在不降强度/不删覆盖的前提下更换等价检查方式 | L2 + 独立 QA 复核（场景改动仍走 G2 审批），版本 +1 | 否 |
| **IN_ENVELOPE_TARGET** | 在 L1 `[TARGET range=min~max]` 预授权范围内调整任务级目标/测量参数；不触碰 HARD、发布硬门、必做范围与覆盖 | **L2 可自主批准（无需人类逐次知情/审批）**，受自主包络策略、次数上限与审计留痕约束 | 否 |
| **RELAX_OUT_OF_ENVELOPE** | 超范围放宽、删除必做 AC、下调硬指标、降低证据标准、删检查/场景覆盖 | 必须人类审批（G2/G3 或负责人），形成带 `approval_id` 的 waiver | 视是否触 L1 底线；若需改 L1 则走 Delta RFC |
| **L1_CHANGE** | L1 意图之间矛盾、不可实现、与 Canon/ADR 冲突、按 L1 无法收敛 | 人类批准 L1 新版本（Delta RFC），L2 重编译契约 | 是 |

### 5.3 自主批准包络（人类不逐次知情，但必须可审计）

按负责人决定：**在 L1 预授权的包络内，L2 可以自主批准，无需人类逐次知情/审批**；这是受约束的授权，不是暗箱：

1. **显式启用**：默认仍保持现有「人工关口默认开」；只有显式配置并启用 `envelope_policy` 的项目/任务类型才启用自主批准，策略版本写入 `acceptance_basis`。
2. **包络边界**（全部满足才可自动批）：
   - 仅 `CLARIFY/TIGHTEN`、`EQUIVALENT_MEASUREMENT`、`IN_ENVELOPE_TARGET` 三类；
   - `TARGET` 必须带 L1 声明的 `range`，调整后数值落在原 range 内，且不累计漂移（始终对 L1 原始范围校验）；
   - 不触碰任何 `HARD`、Canon/ADR、发布硬门、必做组/范围、必交证据标准、批准场景文件内容（场景改动仍需 G2 人工批准）；
   - 同一任务自动批准次数 ≤ 2（可配置更小），连续自动调整仍无法收敛时立即升级为人工/L1 复核；
   - 检查覆盖不减少、契约仍满足 4.2 的覆盖闭合与强度不降级不变量。
3. **审计留痕（必填）**：每次变更写入 `change_id`、提出者任务、`source_req_id/source_ac_id`、原/新标准、`policy_id`、`auto_approver: "L2_ENVELOPE_POLICY/v1"`（绝不得冒充人工）、证据引用、时间、`acceptance_basis` 版本与摘要。自动批准条目进入 `acceptance_basis.change_log` 与最终发布报告的**验收保真摘要**（未改/澄清/等价替换/包络内调整/人工豁免计数）；人类无需逐次批准但可随时审计、查询与撤回，发布前重大变更必须汇总可见。
4. **确定性守卫**：自动批准前由 0-Token 校验器核对上述包络条件；任一不满足即阻断并转人工，不能靠提示词或模型自觉。

### 5.4 什么时候才回去改 L1

仅当满足以下条件之一，由 **L2** 向 L1 发起需求缺陷回流（Delta RFC / `change_request`）：

- 同一阻塞性 AC/检查在达到重试/返工上限后仍失败，且证据证明根因是 L1 标准矛盾、缺失或不可实现，而非实现质量；
- L2 无法在不违背 L1 其他条款/Canon/ADR 的前提下完成验收契约翻译；
- 连续多次契约澄清/包络内调整/人工豁免后仍无法收敛，必须改变 L1 的硬约束或核心意图。

流程：L2 打包失败证据、受影响 AC、建议最小改动 → 人类审批 → L1 产出新 handoff 版本（`diff_summary` 标脏受影响任务）→ L2 增量重编译契约 → L3 按新契约重新验收。其余情况都留在 L2 的敏捷调标回路，L1 保持冻结不动。

## 六、下一阶段实现清单（按顺序）

1. **[x] L1 验收意图标记（本轮完成）**
   - 改动：`deliberation/step3_tree_fill.py`、`deliberation/delta_rfc.py`、`deliberation/adapters/mock_adapter.py`、契约/规格文档；测试：`tests/test_l1_acceptance_intent.py`。
   - 验收：新 L1 输出的四张需求表每条 AC 带合法强度标签；历史无标签默认 `[HARD]`；v1.2 字段格式不变；Step4/Step5 交接兼容。
2. **[ ] L2 验收契约编译与绑定**
   - 模块：`orchestrator/architecture_compiler.py` 或新模块、`se_contracts/context.py`、`se_contracts/release_plan.py`、`se_contracts/check_registry.py`、`se_contracts/scenario_policy.py`、`se_contracts/level2_qa.py`。
   - 产出：每条 L1 AC 的结构化 `acceptance_items`（4.2 字段）、覆盖闭合/强度不降级/源文追溯确定性校验、`acceptance_basis` v3（含契约摘要与 change_log）、E1/任务上下文与 L2 QA 改用契约项；旧 `List[str]` 路径向后兼容期可并存但不再作为最终判定依据。
   - 测试：翻译覆盖全 L1 必做项、缺失/降级/删项被确定性拦截、任务上下文与报告绑定契约摘要、旧计划可读。
3. **[ ] L3 标准变更请求协议（CCR）**
   - 协议：在现有 `exec-protocol/v2`/spool/HTTP 通道增加 `criteria_change_request` 提交与查询；L3 只提交证据包，不自批；L2 接收并进入任务裁决状态；决策结果传回 L3，契约版本变更后旧报告作废/不可复用。
   - 测试：L3 无法改契约/场景；合法证据包能创建 CCR；等待裁决期间不能擅自通过；新版本下须重验。
4. **[ ] 自主批准包络策略与保真审计**
   - 实现 `envelope_policy`（默认关，显式开启）、0-Token 包络校验器（TARGET range 内、覆盖/强度不变量、次数上限）、`acceptance_basis.change_log` 记录 `auto_approver` 不得冒充人工、发布报告验收保真摘要、人工事后审计/撤回入口。
   - 测试：包络内 TARGET 调整自动批准并留痕；HARD/超范围/删项/降覆盖/次数超限必须转人工；自动批准不伪装人类；人类可在报告中看到变更历史。
5. **[ ] L3 反复失败 → L1 回流闭环**
   - 触发条件与证据包固化（5.4），接入现有 Delta RFC/`change_request.py`/`delta_reconciler.py`；L1 新 handoff 版本后 L2 增量重编译并重派受影响任务。
   - 测试：仅根因属 L1 时发起回流；L1 版本升级标脏且未受影响任务复用；非 L1 根因不走改 L1。
6. **[ ] 文档与全量验收**
   - 更新 `AGENTS.md`、`docs/layer1_to_orchestrator_contract.md`、`docs/orchestrator_layer_spec.md`、`docs/l3_release_hard_gate.md` 与相关测试；运行 `python tools/test_gate.py full --jobs 8` 并记录真实结果，再推送 `new-SE`。

## 七、与现有机制的衔接

- 复用：`acceptance_basis` 版本/摘要、G2 `approve_scenarios`、独立 QA 场景编写、`check_registry`、`change_request.py`/Delta RFC、`delta_reconciler` 重试与标脏、人工关口 `approve_pending` 与审计 `auto_approver` 字段。
- 新增的关键差异：L1 AC 只是意图与强度/范围声明；L2 生成并治理可执行 `acceptance_contract`；L3 提 CCR 而不是私下绕过；包络内自动批准显式化、可审计，包络外严格转人工或回 L1。

### 2026-12-21 本地评审进度

新 G2 批次生成 `acceptance-basis/v3`。回放保留已有位置式 `ac_id`，L1 显式
`[REQ-ACn]` 另存为 `source_ac_id`，与原文、强度和范围一起可追溯。SYS 指向
批准的场景文件及其摘要。编排派单、执行生产和合流 QA 读取相同验收项；数值接地
检查使用冻结检查配置。已接单的历史批次继续按现有批准和历史回执核对。

L3 执行端提交 `POST /api/projects/<id>/execution/criteria_change_request`，带当前组
授权、状态修订及 `request` 对象。证据引用必须匹配任务当前尝试的失败检查、文件路径
和摘要。请求走签名执行通道，等待期间阻止该任务提交和该组放行。L2 在
`GET /api/projects/<id>/execution/criteria-change-requests` 查询请求，通过
`POST /api/projects/<id>/execution/criteria-change-requests/<request_id>/reject`
发送签名驳回并保留决议。

G2 批次可使用 `envelope_policy.<project_id>` 配置，显式传入 `enabled: true`、
`task_kinds` 和最多 2 次的 `max_auto_approvals`。可自动批准的请求只修改原始
TARGET 范围内的单一 QA 评审数值，保持单位、措辞、确定性检查和场景不变。L2
写入原文、证据、提出者、原授权、时间、策略和旧依据，从原始批准版重算变更链，
给受影响组签发新 E1。L3 按本地留存请求、原授权和前一版独立计算同一结果后接单。

发布沿用原运营审批的组、引擎、场景及硬门。已合流的候选使用原授权和文件摘要在新
依据下复验并更新回执，旧结论不能通过新发布门。新 v3 批次缺少归因时返回
`attribution_required` 并等待人工点名。

### 2026-12-21 CCR 剩余三项边界实现

1. **版本化撤回（人工签名）**：`POST /api/projects/<id>/execution/criteria-change-requests/<request_id>/withdraw`
   要求显式 `actor`、`signature`、`reason`、`group_id`、`authorization_id`、当前
   `expected_plan_sha256` / `expected_acceptance_basis_sha256`；自动审批主体/模式、
   未签名、未绑定当前组授权、旧 basis 或重复撤回均拒绝。撤回追加
   `change_log` 的 `kind=withdrawal` 条目（记录撤回对象、恢复标准、人工 actor/签名/
   理由、前后计划与依据摘要），契约与计划版本 +1，保留原 G2 批准场景字节与组规则
   复用原审批，并将受影响组置 `REWORK_REQUESTED` 以新 E1 重签/重新授权并复验。
   若撤回触碰硬指标、非 rubric 检查、场景文件或改变任务/组/验收范围，确定性拒绝
   并要求走人工发布/G2 审批；旧计划/旧依据上的重放不再被接受。
2. **等价测量独立复核裁决**：`POST /api/projects/<id>/execution/criteria-change-requests/<request_id>/review`
   仅处理 `envelope_check=requires_independent_review` 的 CCR。记录独立复核主体、
   角色、证据（路径+摘要及证据摘要）、范围（任务/组/验收项精确匹配）、结论、
   理由及绑定计划版本/依据摘要；要求显式 `expected_plan_sha256` /
   `expected_acceptance_basis_sha256` 与当前计划一致，主体可为
   `independent_qa`/`human_director`，可经配置 `independent_reviewers` 白名单限制，
   执行组自身、自动主体与越界范围拒绝。批准追加 `kind=independent_review`、
   契约/计划版本 +1 并重派受影响组复验；不改写批准的 G2 场景字节，也不允许复核
   `EQUIVALENT_MEASUREMENT` 以外的类型或硬指标/场景绑定项（须走既有 G2/L1 审批）。
   已有决议、旧 verdict 或旧 basis 不得复用（返回 stale/冲突）。
3. **CCR → Delta RFC 自动流转**：L1 矛盾 CCR（`change_type=L1_CHANGE`）通过签名
   执行通道进入 L2 后，若有效重试次数
   `max(attempt_count, task.attempts_failed)` 达到阈值（配置
   `l1_escalation.retry_threshold` 或按 `project_id` 覆盖，默认 2），自动经既有
   `build_and_export_change_request` 导出 `change_request.yaml` 与
   `session.change_requests` 记录；新增 `trigger_source=l1_contradiction_ccr`。触发
   原因、证据引用/摘要、阈值、观察重试数与 CCR 关联写入
   `CHANGE_REQUEST_EXPORTED` 的 `audit` 字段、`CRITERIA_CHANGE_ESCALATED_L1` 事件、
   `l1_delta_rfc_escalations` 状态及 CCR 的 `delta_rfc_change_request`；按
   `(task_id, ac_id, 原/新标准)` 去重，重复同步/同矛盾新 CCR 复用同一 change_request，
   未达阈值不生成。CCR 仍保持 `AWAITING_DECISION` 且
   `human_l1_approval_required=true`，不自动批准 L1、不自动升版；手动
   `POST /change-requests` 与 G3 导出路径保留兼容（G3 亦接受新增 trigger_source）。

测试：`tests/test_ccr_boundary_flows.py` 覆盖三项正常/拒绝路径与 L3 变更日志重放；
`tests/test_single_chain_release_e2e.py` 在同一完整 HTML HTTP 发布链中追加人工签名
撤回、受影响组重新授权、新依据复验、真实 Edge 入口、隔离仓标签与 L2 持久化
RELEASED。模型层仍为确定性本地桩，不含付费真实模型收敛验证。

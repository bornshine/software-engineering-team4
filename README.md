# 2D / 轻 2.5D 风格化游戏多 Agent 工作流（v5.0 架构重构）

> **当前阶段**：v5.0 全链路分层解耦架构 —— **第一层（讨论层 / Deliberation Plane v2.1）** 与 **第二层（编排层 / Orchestration Plane v5.0 工程控制面与可视化工作台）** 均已落地并完成契约对齐，层间固定输出契约 **100% 兼容 `layer1-handoff/v1.0 ~ v1.2`**（已闭环全部接口对齐项 Q1~Q10）；**第三层（执行层 / Execution Plane）** 已按版本化模板打通 E1~E12 的离线 Mock 试点与评审看板，真实工种远程接入待续。

> [!TIP]
> **⭐ 历史代码与文档回溯指南（重要）**
> 本仓库已清理早期原型代码与旧版草案，以轻装推进 v5.0 分层解耦架构。
> 所有历史基线——包括 **v1.0 CLI 静态分解**、**v3.0 动态编排可视化平台（`app.py` / `backend/` / `frontend/`）**、**《丝烬幽窟》2D 银河城可玩切片（`hollow_grapple/`）** 以及 **v4.0–v4.3 架构设计文档与评审意见**——均已永久完整归档在 Git 注解标签 **`archive/v4.3-pre-reset`**，随时可一键检出查阅或回滚：
>
> ```bash
> # 切换到重构前完整历史基线（只读查阅）
> git checkout archive/v4.3-pre-reset
>
> # 或按需提取单个历史文件（例如查看旧版 v4.3 架构文档）
> git show archive/v4.3-pre-reset:docs/总体架构设计-九阶段双编排器全链路架构-v4.3.md
> ```

---

## ✦ 一键联调：全链路可视化工作台

```bash
# 单端口同时启动第一层（讨论策划）与第二层（编排执行），支持一键送入编排与变更单 CR 回流 Delta RFC
python studio_app.py --mock --demo-seed --port 8080
```

* 访问 `http://127.0.0.1:8080/`，在顶栏切换 **01 讨论策划**、**02 编排**、**03 执行**。各层可直接访问 `/deliberation/`、`/orchestrator/` 和 `/execution/`。
  * **正向交接（L1 → L2）**：第一层 Step 5 点击「确认定稿并导出」后，直接点击 **「✦ 送入第二层编排 →」**（或顶栏居中金标推送按钮 /「项目链路」面板）自动载入或 Delta 升版至第二层，并跳转展开 DAG 与 CPM；第二层交接包下拉框也会自动发现 `handoff/` 下的讨论层产出；
  * **反向回流（L2 → L1）**：在第二层「发起变更单 CR」弹窗中点击 **「✦ 导出并回流第一层 Delta RFC →」**，自动导出 `change_request.yaml` 并直接拉起第一层 Delta RFC 升版流程（Tier A 自动出新版待定稿）；
  * 顶栏「模型配置」提供讨论层、编排层和执行层的配置入口，保存后热更新。

### 执行层独立入口与模型配置

从仓库根目录启动 Studio。下面的命令为随仓库提供的「西游·女儿国」加载执行模板，并允许通过工作台把执行层从默认 Mock 模式切换到真实 API。

```powershell
python -m pip install -r requirements.txt
python studio_app.py --execution-demo --port 8080
```

在 **模型配置 → 执行层 · 第三层 (10~16)** 中选择执行项目。项目可配置 4 至 10 个执行 AI，程序、叙事、美术、音频各至少 1 个。四个工种各有 1 个验收 AI，项目另配 1 个分派 AI 和 1 个合流 AI。每个角色可选 CLI、API 或 Mock。点卡片右侧「⋯」可填写接口地址、密钥环境变量名或本机保存的 API Key。兼容网关地址需包含 API 前缀，例如 `https://gateway.example/v1`。切换到「实时模型」可设置批量配置，点击「套用本层全部」后再保存。离线仿真下也可以编辑和保存配置。

在项目开始前选定「真实 API」并保存。项目配置按修订保存，新增调用立即使用最新配置。分派 AI 从满足依赖、容量和权限的候选组中选择，并为各子项推荐同工种执行 AI，派发授权由编排器签发。「生成并提交」调用工种执行 AI，再由对应的验收 AI 审查需求、文件文本和确定性检查证据。二进制文件用 Base64 传回，格式、尺寸和音频等由 L1 校验。合流 AI 给出已批子项的集成顺序与对接说明，候选包仍由系统核对摘要、写域和依赖。RIGID／抽样审批、E8 技术接收和里程碑生效继续使用已有流程。正式 E8 通过 `execution_integration.checks.require_real_e8` 启用。

可在另一个终端启动独立入口，该进程代理已经运行的 Studio，两个入口共用项目、快照和事件流。`/screen/` 提供只读大屏。`--mock` 启动的实例只运行离线流程。

```powershell
python execution_app.py --port 8081 --studio-port 8080
```

执行配置接口位于 `GET/POST /execution/api/projects/{project_id}/execution/ai-settings`。保存请求包含上次读取的 `revision` 和完整的 `roster`，修订过期返回 HTTP 409。读取与保存均返回当前生效模式。界面和接口的配置写入仅对本机同源请求开放。

---

## ⭐ 给第二层（编排器）开发者的快速对接入口

* **固定输出接口契约（必读）**：**[docs/layer1_to_orchestrator_contract.md](docs/layer1_to_orchestrator_contract.md)**
  * 第一层输出已完全锁死为：`manifest.json` + `MASTER_GDD.md`（附 `gdd_index.yaml`）+ **4 张工种纯需求表**（叙事 / 美术 / 音频 / 程序系统）+ 外部长期记忆（`canon_registry.yaml` / `ADR`）；
  * 彻底取消长篇“圣经”概念，保证 **100% 纯 What、零引擎/How 污染、跨表 `state_id / event_id` 全闭合**，并内置 `canonical_sha256` 与 `diff_summary.yaml` 协议，直接支持编排器自动建图、断点续跑与 DAG 增量标脏重排。

---

## 第一层：讨论层（Deliberation Plane）v2.1 设计总览与快速启动

```bash
# 一键启动讨论层「沉静牌桌」可视化工作台（离线高保真 Mock 仿真，零 API Key 直接可玩）
uv run --with "pydantic>=2.10.0" --with "PyYAML>=6.0.1" python deliberation_app.py --mock --port 8765

# 运行第一层端到端单测（含直接通过第二层 strict 严格模式契约校验与 Delta RFC 升版）
uv run --with "pydantic>=2.10.0" --with "PyYAML>=6.0.1" python -m unittest tests/test_deliberation_v2.py -v
```

* **完整工程规范**：**[docs/deliberation_layer_spec.md](docs/deliberation_layer_spec.md)**
  * **Step 0 · 轻量定界入口**：已填 5 行极简表单 `$0` 直通；贴自然语言段落才走 1 次轻量解析（强制 `source_quote` 溯源）；支持 `diverge / refine` 发散模式切换，只画球场边线与留白。
  * **Step 1 · 纯角度自由抽卡、玩法骨架绑定与硬融合**：发散与算账物理分离——1A 只喂单纯切入角度词（不塞机制模板、不提前算成本防锁死脑洞），仅卡 **「具体动作 / 博弈代价 / 反差钩子」三句玩法骨架**（`refine` 模式走 1 原意 + 2 换角度对照）→ 1B 集中算账（`$0` 销毁超体量与伪玩法 `RED` 卡，`YELLOW` 附 1 句缩水可行改法）→ 1C 人类导演对比拍板（支持本柱 Reroll 或解锁柱 1 回溯）→ 1D 两两融合三态判官（`COMPATIBLE / ADAPTABLE / INCOMPATIBLE`）。
  * **Step 2 · 唯一双主干游戏树骨架 + 五方常驻「版本改稿收敛制」**：第一主导支柱先发 3~5 句开局定调备忘防锚定 → 主策起草 `骨架 v0`（提前锁定 `Root 四锁`、`tree_path ↔ GDD-Mxx` 映射、`ST_*/EVT_*/IN_*` 符号签名表与 `onboarding_phase`）→ 五方常驻圆桌盲审交分级修改单 → **`$0` 路径血缘初聚 + 1 次轻量语义冲突归类**（堆 A 主策单步批复并可主动升级；堆 B 涉事 2~3 方迷你专场走 3 条死出口）→ 主策合稿 `骨架 v1 + Diff`（改 `Root` 附受影响子节点影响面），四方只验 Diff 锁死（`v2` 仍踩红线转人类裁决）。
  * **Step 3 · 沿同一棵树单遍填充（两拍接力 + 整表复述）**：3A 符号已锁定可真并行，仅出系统规则与跨场景通用表现 + `system_interaction_matrix`；3B 场景叶子并行且节点内实行 **“牵头方先写 5 行情绪节拍 → 其余唤醒工种并行填场景绑定需求”**（不开会、防割裂），同步产出可选 `size_hint`；3C `$0` Python `Tree Reduce` 确定性归并；3D 四工种通读各自整张表输出全局 `understanding_echo`。
  * **Step 4 · 写后硬规则审计与体验体检**：`$0` 机械检查（5 槽位 / 零 `TBD` / 双向 `explicit_na_refs` / 零 How 黑名单 / 首 5 分钟新概念 ≤3 / ID 闭合）+ 轻量体验、纯 What 抽象层、整表回述与 `Canon` 体检（超体量好点子旁路 `GOLDEN_SPARK`），单节点定向补丁设 2 轮熔断上限与签名联动检查。
  * **Step 5 · 人类导演终审交付 & 树快照/记忆写回**：终审签字后按统一 `canonical_sha256` 规范冻结交付包（含 ADR 与参考图哈希），并在 `.deliberation/` 持久化树源码快照，支撑 Delta RFC 由 `$0` 脚本自动精确生成 `diff_summary.yaml`。

![第一层讨论层单树与版本改稿收敛架构图（v2.0 基线，v2.1 完整 Mermaid 见规范文档）](docs/assets/deliberation_layer_flowchart.png)

---

## 第二层：编排层（Orchestration Plane）v5.0 工程框架与可视化控制台

```bash
# 一键启动第二层编排器可视化控制台（默认端口 8000，与第一层 8765 并行不冲突；离线高保真 Mock 仿真，零 API Key 开箱即用）
python app.py --mock --port 8000
# 或使用 uv：
uv run --with "pydantic>=2.10.0" --with "PyYAML>=6.0.1" python app.py --mock --port 8000

# 运行第二层编排器验收单测（19 项，覆盖 O1~O18 核心验收标准与 v1.0~v1.2 契约兼容）
python -m unittest tests/test_orchestrator_v1.py -v

# 运行全仓库测试集（66 项 = 第一层 7 + 第二层 19 + 执行层试点 31 + 桥接 8 + 远程 1；全量约 6~7 分钟）
python -m unittest discover -s tests -v
```

* **完整工程规范**：**[docs/orchestrator_layer_spec.md](docs/orchestrator_layer_spec.md)**（v1.1，含 18 章架构规范、5 张 Mermaid 图与 O1~O18 验收清单）
* **核心编排引擎（`orchestrator/`）**：
  * **入库校验与隔离**：强制校验人类签字、上游拦截器、逐文件与包级 `canonical_sha256`（兼容 `v1.0 ~ v1.2`），物理隔离 `memory/ideas_backlog.md` 防止废案泄露。
  * **确定性 DAG 建图与 CPM 排期**：0-Token 从四张纯需求表与 `gdd_index.yaml` 展开 `技术定型 → 四工种生产 → 模块联调 → 封版终验` 四阶段 DAG，基于单最长路径 `max(EF)` 计算主/辅双口径进度、四级派单优先级与独立资源排队等待耗时。
  * **沙箱 Git 与 `git worktree` 并发隔离**：每个项目在 `workspace/<project_id>/` 下独立建库，每次任务尝试使用独立 `git worktree` 与按 `req_id` / `gdd_id` 划分的独占写目录；越界改动立即拦截保存审计补丁并销毁脏工作树，主线程串行合入、统一生成 `game/src/generated/`、冒烟失败自动回滚、封版打 `spec/<version>` 标签。
  * **两级独立质检与 G1~G4 零绕过人工门禁**：独立生成 `scenario/v1` 只读验收场景 → L1 确定性脚本校验（标识符、场景回放、色板/位图、WAV 音频解码与削波）→ L2 独立 QA 审阅（判定 `REQUIREMENT_DEFECT` 强制要求原文逐字引用防甩锅）与人工抽检；完整支持 G1 技术定型、G2 异常决策与跳过豁免、G3 变更提单、G4 封版签字或退回闭包。
  * **Delta RFC 增量热重排与 6 工种热插拔 Worker**：消费新版本交接包与 `diff_summary.yaml` 自动排空在途任务并精准复用未受影响的已完成产物（标准双版本夹具 `xiyou-nverguo v1.0.0 → v1.1.0` 实测 7 复用 / 5 重跑）；内置 `WorkerRegistry` 支持 6 大工种 `mock / api / cli` 零重启热切换、预算守卫（`BudgetGuard`）、密钥脱敏与断点崩溃恢复。
* **可视化控制面（`frontend/` + `app.py` REST API / SSE 实时流，沉静牌桌风格）**：
  1. **交接包头与执行控制栏**：项目与双版本夹具（`v1.0.0` / `v1.1.0`）加载/升版/重置、单步 Step / 推进一波 / 自动执行 / 暂停 / 取消在途，以及主/辅双口径进度、预算守卫与门禁计数 KPI 卡片；
  2. **4 阶段 × 6 工种泳道 DAG**：正交总线 SVG 依赖连线，支持「全部 / 聚焦选中 / 仅主关键路径」过滤与主关键路径高亮；
  3. **CPM 甘特图**：直观展示 `[ES..EF]` 基线工期、返工延期、`slack` 浮动与独立资源排队等待段；
  4. **任务详情、全链路血缘与 Mock 故障注入抽屉**：追踪 `Task → req_id → GDD-Mxx → ST_*/EVT_*/IN_* → Canon/ADR → Git Commit`，支持一键注入失败、越界写入或需求缺陷用于现场演示；
  5. **G1~G4 人工门禁待办栏与变更单（CR）弹窗**：支持在线审批 G1/G2/G4、导出标准 `change_request.yaml`；
  6. **Delta RFC 增量对比视图**：清晰列出本次升版的保留复用、标脏重跑与废弃归档任务明细；
  7. **编排内核原理监控视图**：实时高亮 7 态项目状态机、并发槽位占用、真实沙箱 Git 提交历史与 SSE 事件流。

---

## 第三层：执行层（Execution Plane）模板 v1 执行框架与评审看板

执行层根据部署方提供的版本化 YAML 接管编排 DAG 中的生产任务，支持纯程序组和按需叙事、美术、音频。

```bash
# 一键启动执行层评审看板（与第二层编排器共用 8000 端口控制台；离线高保真 Mock 仿真，零 API Key 开箱即用）
python app.py --mock --execution-template examples/execution/xiyou.yaml --handoff fixtures/handoff/xiyou-nverguo/v1.0.0 --port 8000
# 或使用 uv：
uv run --with "pydantic>=2.10.0" --with "PyYAML>=6.0.1" python app.py --mock --execution-template examples/execution/xiyou.yaml --handoff fixtures/handoff/xiyou-nverguo/v1.0.0 --port 8000

# 运行执行层试点单测（31 项，覆盖 E1~E12 模板、容量、重排与 Git 交付）
python -m unittest tests/test_execution_pilot.py -v
```

* **完整接入说明**：**[docs/execution_layer_template.md](docs/execution_layer_template.md)**（模板 v1：版本化模板字段、E1~E12 归属、写域/容量/预算校验、运行期重排限制与生产接入边界）
* **核心执行引擎（`orchestrator/execution*.py`）**：
  * **E1/E2 派活与领活**：编排器以 DAG 和技术契约投影版本化模板（`execution-template/v1`），`dispatch` 发布组授权，`claim` 签发领取世代与有效期；单组子项上限默认 60，程序恒为必备核心，美术、叙事、音频按清单必备。
  * **E3~E6 提交、审批与看板快照**：`submit` 写入不可变产物版本与摘要，`approve`/`reject`/`revoke` 校验件版本与状态修订；刚性三档 AUTO/SAMPLE/RIGID，抽样用组级 `sample_seed` 确定性随机；看板读取 E5 快照与 `part_completed` 工种进度，`events`/`events/stream` 提供审计。
  * **落地 1:1 与 E7 任务内合流**：每件非程序子项派生一个 `SYS-LND-<源任务>` 落地子项；`candidate` 核对全部应交项的审批、写域、摘要与落地绑定，合流只产对接件不改原产物；`deliver` 是人类终验后发出的任务包。
  * **E8 技术接收与人工生效**：编排适配器 `receive` 隔离导入实际文件，复跑 INTEG/L1 并记录基线与证据；人类 `activate` 批准后才快进本地项目工程，成功回执驱动下一组；真实构建或冒烟未执行时显示 `NOT_RUN`。
  * **E9/E10/E12 打回、告警与容量**：任务包终验或里程碑审批时展开「打回」表单，选择责任范围、候选证据并填写原因；确定性模拟判责按证据匹配给置信度，低于 0.6 等待人工确认；件级返工重新领取并验收目标件，受影响的派生件随之作废，任务内合流重新生成候选；编排集成判责只发通知，已交付包返回技术接收。人类打回 3、5、7 次发一、二、三级警告（机器缺口独立统计），第 7 次暂停该件，默认 72 小时无人处置冻结受影响下游（B-5 冻结方案，不自动降标），每条原因独立记录；人工可在件卡按原标准开启新轮或放弃整组，解除最后一条冻结原因后，必需下游仍等待上游重新交付、合入和生效；隔离演示配置可用 `execution_freeze_hours` 缩短验证时间。默认全层 10 个领取槽位，单工种 3 个，程序 4 个；项目预算到顶、没有可用槽位或达到显式配置的待批深度时，新增派发或领取会等待；`exec_status` 上报可用容量、等待深度与预算。
  * **运行期重排**：发布执行计划后，打开「修改运行期依赖」，可增加组内任务或组间依赖，也可移除运行期新增的边；后端在同一事务比对规格、修订号、图摘要，校验任务图与组/检查点等待关系后再发布新修订；受影响的候选和领取作废，输入指纹匹配的已批件复用；组间依赖仍等待当前规格的上游工程合入和审批生效；已有生效包的输入由正式 Delta 升版，旧记录缺少输入指纹时变更涉及的产物需重做。
* **评审看板（`frontend/execution.js`，编排器控制台内的「执行层」视图，不是独立工作台）**：
  1. **执行容量面板**：全层与各工种领取槽位占用、待批队列深度与最老待批年龄、预算调用次数与费用（编排账本与执行层模拟提交单列）；
  2. **分母进度总览**：已批/总数/待人工审批/缺件；按工种分行显示客观通过、默认通过、待批、缺件、在做、阻塞；
  3. **件卡操作**：派发、领取、提交、批准、打回都在件卡上完成；三级警告标明第几轮、冻结时间或已冻结下游，冻结原因逐条列出；
  4. **判责记录**：最近 8 条分派判责单，含模拟置信度；待人工确认的项显示判责理由；
  5. **事件时间线**：SSE 实时事件流，每 5 秒刷新；
  6. **远程同步**：远程试点下显示「同步 E1/E8」按钮，编排端消费落盘后确认，支持重发去重与重启恢复；
  7. **运行期重排入口**：看板内直接修改运行期依赖，修订号与摘要 CAS 校验，过期写入拒绝。

```mermaid
flowchart LR
    A["E1 / E2<br/>派活与领活"] --> B["E3~E6<br/>提交 · 审批 · 看板快照"]
    B -->|AUTO / 未抽中| C["默认通过"]
    B -->|RIGID / 抽中| D["上帝按件批"]
    B -->|硬伤| E["E9 / E10 / E12<br/>打回 · 告警 · 容量上报"]
    E --> A
    C --> F["落地子项<br/>SYS-LND- 1:1"]
    D --> F
    F --> G["E7 任务内合流<br/>候选 + E6 快照"]
    G --> H["E8 交付<br/>技术接收 + 人工生效"]
    H --> I["下游放行<br/>回执驱动下一组"]
```

西游通过同一模板入口运行。从仓库根目录执行上述启动命令，访问[本地编排控制台](http://127.0.0.1:8000/)。如需与现有项目隔离，可通过 `--config` 传入一份设置了独立 `state_root` 和 `workspace_root` 的运行配置。`--execution-demo` 仍可加载同一外置配置。从[配置样板](examples/execution/template.yaml)开始，填写实际交接和编排 DAG 的标识。

1. 加载内置 `xiyou-nverguo v1.0.0`。在编排门禁确认 G1，切到「执行层」，点击「推进技术任务」完成 `TECH-001`，再派发 M01。M02 此时等待 M01 生效。
2. 领取并生成程序和叙事产物。叙事件可先填写理由打回，再领取、提交并批准新版。程序通过客观检查且叙事获批后，领取并生成派生落地项。
3. 生成合流候选，依次点击「终验通过并交付」和「运行技术接收检查」。工作台会显示本地工程基线、候选提交和联调检查证据。技术接收期间，工程 `main` 仍指向原基线。
4. 点击「确认里程碑生效」。候选在干净、基线一致的本地工程 `main` 上快进后，M02 显示可派发。对 M02 重复领取、审批和交付。若发生冲突或基线变化，处理本地工程后重新技术接收，并核对新的候选提交再批准。

西游配置显式声明程序、叙事、落地和 M01 → M02 依赖。各组使用独立的执行审批检查点，业务里程碑和 CPM 继续由原任务图提供。`GET /api/projects/{project_id}/execution` 的 `plan.groups[].depends_on` 和 `groups[组 ID].items[子项 ID].depends_on` 提供组间和组内依赖，基础 DAG 可通过 `/graph` 查询。

产物由确定性 Mock Worker 生成。实际导入、写域与摘要核对、落地绑定及 INTEG 场景复跑在隔离工作树执行。构建与冒烟显示「未运行」。批准后只快进编排器的本地项目工程沙箱，生效回执和原调度的源任务状态可以在重启后恢复。首版历史仅保留为本地包记录。

把下列两项加到独立运行配置，便可走看板验证容量。派发 M01 后先领取程序，叙事会等待槽位。提交程序后可领取叙事，提交叙事会占满待批队列。批准后可继续落地。在叙事已领取时新增 `SYS-001 → NAR-001`，看板会显示程序已批保留、叙事领取撤销及落地项待重做；新增反向依赖会被拒绝。

```yaml
execution_capacity:
  total: 1
  pending_review: 1
```

完整工种接管、真实模型判责、Worker 池弹性和验收心跳、按件真实模型计费、降标和单件豁免留待后续接入。

## 仓库核心文档与课程基线清单

| 文档路径 | 角色 / 状态 | 说明 |
| :--- | :--- | :--- |
| **[docs/layer1_to_orchestrator_contract.md](docs/layer1_to_orchestrator_contract.md)** | **已锁定契约（v1.2 · 已闭环 Q1~Q10）** | 第一层 → 第二层编排器固定交接包规范、字段级 Schema（含 `focus_tier` / `tree_path` / `size_hint` / `understanding_echo` / `[IN_*]` 前缀与 `canonical_sha256` 算法）与 Delta RFC 升版协议 |
| **[docs/deliberation_layer_spec.md](docs/deliberation_layer_spec.md)** | **终版规范（v2.1）** | 第一层讨论层 v2.1 工程规范：纯角度自由抽卡与玩法骨架绑定、防锚定与语义分拣改稿收敛、符号前置与两拍接力单遍填肉、写后审计熔断与树快照 Delta RFC |
| **[docs/orchestrator_layer_spec.md](docs/orchestrator_layer_spec.md)** | **终版规范（v1.1）** | 第二层编排器工程规范：契约入库校验、0-Token DAG/CPM 调度、沙箱 Git/Worktree 隔离并发、两级质检、G1~G4 门禁、Delta 增量热重排、7 视图可视化与 O1~O18 验收清单 |
| **[docs/execution_layer_template.md](docs/execution_layer_template.md)** | **接入说明（v1）** | 执行层版本化模板字段、E1~E12 归属、写域/容量/预算校验、运行期重排限制与生产接入边界 |
| **[docs/assets/deliberation_layer_flowchart.png](docs/assets/deliberation_layer_flowchart.png)** | 架构图（v2.0 基线） | 第一层讨论层单树与版本改稿收敛架构流程图（最新 v2.1 流程见 `deliberation_layer_spec.md` 内嵌 Mermaid） |
| [docs/group4-process-design.pdf](docs/group4-process-design.pdf) | 课程基线 PDF（保留） | 第四组全流程软件工程过程设计基线文档 |
| [docs/multi-agent-discussion-workflow-design-v1.2.pdf](docs/multi-agent-discussion-workflow-design-v1.2.pdf) | 课程基线 PDF（保留 · 已停用） | 早期课程基线文档（仅作档案保留，v2.0 讨论架构已彻底独立重构） |

---

## 当前仓库目录结构

```text
software-engineering-team4/
├── README.md
├── requirements.txt
├── .gitignore
├── deliberation_app.py                                    # 第一层讨论层工作台启动入口（默认端口 8765）
├── studio_app.py                                          # 第一层 + 第二层统一全链路可视化工作台入口（默认端口 8080）
├── studio/                                                # 双层统一服务器与跨层桥接接口（/api/studio/*）
├── studio_frontend/                                       # 双层统一工作台顶栏外壳与跨层链路看板前端
├── deliberation_runtime.yaml                              # 第一层运行与模型配置
├── deliberation/                                          # 第一层讨论层核心引擎
│   ├── step0_boundary.py ~ step5_handoff.py               # Step 0~5 全链路（定界 / 抽卡 / 骨架 / 填充 / 审计 / 交付）
│   ├── delta_rfc.py                                       # Delta RFC 升版与 diff_summary 自动生成
│   ├── adapters/                                          # mock / api / cli 热插拔模型适配器
│   ├── engine.py / server.py / state_store.py             # 编排、HTTP/SSE 服务与树快照持久化
│   └── schemas.py / runtime_config.py                     # 数据模型与运行配置
├── deliberation_frontend/                                 # 第一层「沉静牌桌」可视化工作台前端（含三层模型配置中心）
├── data/
│   └── angle_cards.yaml                                   # 第一层 Step 1 纯角度抽卡词卡库
├── app.py                                                 # 第二层编排器 + 执行层控制台启动入口（默认端口 8000）
├── orchestrator_runtime.yaml                              # 编排器并发、估算、策略与 Worker 配置
├── orchestrator/                                          # 第二层编排器核心框架 + 第三层执行层
│   ├── contract_validator.py / handoff_loader.py          # 契约入库校验与交接包加载（v1.0 ~ v1.2）
│   ├── dag_builder.py / cpm.py / estimator.py             # 确定性 DAG 建图、CPM 排期与预算估算
│   ├── engine.py / project_fsm.py / state_store.py        # 7 态项目状态机、调度主循环与状态持久化
│   ├── git_sandbox.py / workspace_manager.py              # 沙箱 Git 与 git worktree 并发隔离
│   ├── delta_reconciler.py / change_request.py            # Delta 增量热重排与变更单（CR）导出
│   ├── context_packer.py / tech_bootstrap.py              # 上下文打包与工程基线初始化
│   ├── budget_guard.py                                    # 预算守卫（超预算暂停派单）
│   ├── verifier/                                          # L1 确定性脚本校验与 L2 独立 QA 审阅
│   ├── workers/                                           # mock / api / cli 6 工种热插拔 Worker 注册表
│   ├── execution.py                                       # 执行层 E1~E8 计划、领取、提交、审批、交付与技术接收
│   ├── execution_plan.py / execution_config.py            # 执行模板解析、E1 结构投影与写域授权
│   ├── execution_capacity.py / execution_revision.py      # 容量槽位控制与运行期依赖重排（修订号 + 摘要 CAS）
│   ├── execution_rework.py / execution_integration.py     # 判责返工、跨组合流与 E8 隔离导入校验
│   └── execution_artifacts.py / server.py / schemas.py    # 产物清单、REST/SSE 服务与数据模型
├── frontend/                                              # 第二层编排器 7 视图实时可视化控制面前端（含执行层看板）
├── examples/
│   └── execution/                                         # 执行层模板样板（通用 template.yaml / 西游 xiyou.yaml）
├── fixtures/
│   └── handoff/xiyou-nverguo/                             # 标准双版本交接包测试夹具（v1.0.0 与 v1.1.0 Delta 升版包）
├── tests/
│   ├── test_deliberation_v2.py                            # 第一层全链路与严格契约联调单测（7 项）
│   ├── test_orchestrator_v1.py                            # 第二层编排器 O1~O18 与 v1.2 兼容单测（19 项）
│   └── test_execution_pilot.py                            # 执行层 E1~E12 模板、容量、重排与 Git 交付校验单测（31 项）
└── docs/
    ├── deliberation_layer_spec.md                         # 第一层讨论层 v2.1 工程设计规范
    ├── layer1_to_orchestrator_contract.md                 # 第一层 → 第二层固定输出契约（v1.2 · Q1~Q10 闭环）
    ├── orchestrator_layer_spec.md                         # 第二层编排器 v1.1 工程设计规范
    ├── execution_layer_template.md                        # 执行层模板字段、E1~E12 归属与生产接入边界
    ├── assets/
    │   └── deliberation_layer_flowchart.png               # 第一层单树与版本改稿收敛流程图（HiDPI）
    ├── group4-process-design.pdf                          # 保留：课程基线设计 PDF
    └── multi-agent-discussion-workflow-design-v1.2.pdf    # 保留：早期基线 PDF（档案留存）
```

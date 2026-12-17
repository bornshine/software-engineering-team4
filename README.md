# 2D / 轻 2.5D 风格化游戏多 Agent 工作流（v5.0 架构重构）

> **当前阶段**：v5.1 彻底分层解耦架构 —— 物理拆分为共享底座（`se_contracts/` + `se_llm/`）与三层零跨层导入的独立包：**第一层（讨论层 `deliberation/`）**、**第二层（纯编排与独立验收控制面 `orchestrator/`，零生产 Worker、零内嵌执行引擎）** 与 **第三层（独立执行层服务 `execution_plane/` + `execution_app.py`）**。L2 ↔ L3 严格通过 `exec-protocol/v2`（HMAC-SHA256 + 内容寻址 `ArtifactBlobStore`）通信；`TECH-001` 以 `BOOTSTRAP` 组交 L3 生产并在生效后由 L2 注入权威 `scenario_replay.mjs` 回放器；`INTEG` 取消手写接线并由 L2 确定性生成 `module_binding.json` 与 `game/src/generated/*.json`；L3 内置确定性 ART(SVG)/AUD(16-bit PCM WAV) 资产合成器。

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

## ✦ 一键联调：彻底解耦三层独立进程启动

```powershell
# 推荐：一键拉起独立第三层执行服务 (8081) + 第一/二层 Studio 门户 (8080，反向代理 /execution/* 与 /screen/*)
# 启动器会为两端生成互补角色的共享目录通道配置（E1/E8 事件，非 HTTP 代理），并支持用 --runtime-root 指定隔离状态根。
python run_all.py --mock --demo-seed --studio-port 8080 --execution-port 8081

# 或分终端独立启动各层服务（物理进程完全解耦）：
# 1) 独立第三层执行层服务（真实 SQLite + 执行 AI Roster，不再依赖 Studio 内存）：
python execution_app.py --execution-template examples/execution/xiyou_v2_full.yaml --port 8081
# 2) 独立第二层纯编排控制面（仅管理 DAG/CPM/门禁/E1-E8/L1-L2 验收/Git main）：
python app.py --mock --port 8000
# 3) 或启动 L1+L2 Studio 门户并指向独立执行层：
python studio_app.py --mock --demo-seed --execution-url http://127.0.0.1:8081 --port 8080
```

* 访问 `http://127.0.0.1:8080/`，在顶栏切换 **01 讨论策划**、**02 编排**、**03 执行**（独立执行层直连地址为 `http://127.0.0.1:8081/execution/`，只读大屏 `/screen/`）。
  * **默认入口的通道配置**：`run_all.py` 为 Studio 内的 L2 与独立 L3 生成同一项目、规格、模板、通道 ID 和共享目录的互补角色配置，通道模式为 `spool`（HMAC-SHA256 共享目录）；`--exec-port` 与文档参数 `--execution-port` 等价。传给 Studio 的 `--execution-url` 在默认模式下仅代理页面与接口。显式指定 `--transport http` 可改用上游双向 HTTP 桥和 `--shared-blob-dir`，不会同时投递到共享目录。顶栏「项目链路」显示两端项目与版本、通道模式、待确认数和最近错误。
  * **正向交接（L1 → L2）**：第一层 Step 5 冻结交付包后，直接送入第二层展开 DAG/CPM 与 `contracts/*` 基线；
  * **控制面派单与验收（L2 ↔ L3，`exec-protocol/v2`）**：
    * **BOOTSTRAP 组（`TG-BOOTSTRAP-TECH`）**：`TECH-001` 工程骨架由 L3 生产，L2 独占写 `contracts/*`，E8 技术接收通过后自动注入权威 `game/tools/scenario_replay.mjs` 回放器并快进 `main`；
    * **四工种拆分与合流**：支持 v2 单模块拆组与纯非程序组（如 `CORE` + `MEDIA`），L3 内置 `asset_synth.py` 将 ART/AUD 意图清单确定性合成为合标 SVG/WAV；E8 接收时 L2 确定性生成 `module_binding.json` 与 `game/src/generated/*.json`，执行 L1 + 构建冒烟 + 独立 L2 QA（发现 `REQUIREMENT_DEFECT` 自动挂起并升级 G3 变更单，不打回 L3 死循环）；
    * **反向回流（L2 → L1）**：G3 导出 `change_request.yaml` 回流第一层 Delta RFC，升版时 L2 通过 `E1_CONTROL (REVOKE_SPEC)` 通知 L3 撤回旧版授权并精准复用未受影响产物。
  * **模型配置彻底分层**：讨论层配置位于 `/api/settings/agents`，编排层**仅保留独立 QA 审阅模型**（`/api/settings/qa-model`），执行层 10~16 个生产/验收/分派/合流 AI 配置独立托管于 `execution_app.py`（`/execution/api/projects/{project_id}/execution/ai-settings`），远程模式下同样支持实时 AI Roster。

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

### 游戏引擎插件：Godot 4 / HTML5（启用即自动选型）

执行层技术栈由 `engine_plugins/` 插件接口解耦，仓库内置两个面向执行层的插件（默认停用）：

* `plugins/engines/godot4-2d/`：Godot 4（2D / GDScript），**通过用户自行安装并启用的 Godot AI MCP 插件（`addons/godot_ai`）控制 Godot 编辑器**（`mcp_client.py` 实现 streamable HTTP MCP 客户端，`mcp_bridge.py` 提供命令行控制桥）；自动探测本机 Godot 4 CLI（支持 PATH、`GODOT_BIN`、注册表、常见安装目录与磁盘根目录便携版，多版本取最高稳定版，Windows 优先 `*_console.exe`），并生成 `game/project.godot`、`scenes/main.tscn`、`src/main.gd` 与 `tools/*.gd` 无头验收脚本（`--headless --no-header` 输出纯净 JSON 供离线确定性校验）；
* `plugins/engines/html5-web/`：HTML5 Web（Canvas 2D / Vanilla JS，零构建），自动注入 `game/index.html`、`src/main.js`、本地静态服务器与 Node 无头构建/回放脚本。

在工作台「引擎插件」面板点击「**启用并选用**」（或 `POST /api/studio/engine-plugins/configure` 开启插件）后，系统会自动将该技术栈设为当前选型；之后从第一层送入第二层且未显式指定引擎的项目，会自动生成对应的 `TechProfile`、工程骨架、AI 规范与验收脚本并开始制作。多个插件同时启用时最近启用的生效，停用当前插件会自动回退到其余已启用插件或内置 `web-canvas-ts`。插件开发与扩展说明见 **[docs/ENGINE_PLUGIN_SDK.md](docs/ENGINE_PLUGIN_SDK.md)**。

> **Godot 插件必须走 Godot AI MCP**：本平台的 Godot 插件是本系统控制 Godot 软件的工具，**必须经用户自行安装并启用的 Godot AI MCP 插件（`addons/godot_ai`）才能操作 Godot 编辑器**，没有 MCP 就无法操作；本平台**不会替用户安装、启用或配置 MCP**，也不会修改用户项目的 `addons/` 或 `project.godot`。面板会分别如实展示 Godot 引擎与 MCP 状态（未安装 / 服务未运行 / 未连接编辑器 / 已连接会话）；控制工具 `python plugins/engines/godot4-2d/mcp_bridge.py <status|sessions|launch|call>` 可查询状态并通过 MCP 控制 Godot（建脚本、改场景、运行游戏、截图、读日志等）。执行层 L2/L3 核心代码未做改动。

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

## 当前仓库目录结构（v5.1 彻底解耦 4 包架构）

```text
software-engineering-team4/
├── README.md / requirements.txt
├── run_all.py                                             # 一键并发启动独立 L3 (execution_app.py) + Studio 门户
├── deliberation_app.py                                    # 第一层讨论层独立入口（默认 8765）
├── app.py                                                 # 第二层纯编排控制面独立入口（默认 8000）
├── execution_app.py                                       # 第三层独立执行层服务入口（默认 8081，含 /screen/ 只读大屏）
├── studio_app.py                                          # L1+L2 统一工作台门户（支持 --execution-url 反向代理独立 L3）
├── se_contracts/                                          # 【共享契约底座】零业务状态：schemas / protocol(v2+ArtifactBlobStore) / level1 / scenario_runner / contracts_builder / templates/scenario_replay.mjs
├── se_llm/                                                # 【共享模型传输底座】http_client(多厂商+计价) / cli_client(本地 CLI 运行时)
├── deliberation/                                          # 【第一层：讨论层】零 orchestrator/execution_plane 导入
├── orchestrator/                                          # 【第二层：纯编排控制面 + 独立验收面】零生产 Worker、零 execution_plane 导入
│   ├── engine.py / server.py / job_runner.py              # 控制面主引擎、纯控制面 REST/SSE 与异步控制作业
│   ├── e1_planner.py / execution_channel.py               # E1 组规划器与 HMAC Spool/HTTP/InMemory 协议通道
│   ├── e8_receiver.py / harness_bootstrap.py              # E8 隔离 worktree 接收、权威回放器注入、确定性模块注册与主分支快进
│   ├── workspace_manager.py / git_sandbox.py              # 主沙箱 Git 与只读/候选隔离 worktree（无生产尝试工作区）
│   ├── contract_validator.py / dag_builder.py / cpm.py    # 契约入库校验、0-Token DAG/CPM 与 Delta 增量重排
│   └── verifier/ (level2_qa.py / qa_client.py)            # 独立 L2 QA 审阅与仅 QA 模型配置
├── execution_plane/                                       # 【第三层：独立执行层】零 orchestrator/deliberation 导入
│   ├── server.py / service.py / remote.py                 # 独立 L3 HTTP 服务、SQLite 状态机与 HMAC v2 传输
│   ├── ai.py / asset_synth.py / mock_producer.py          # 执行 AI Roster、确定性 SVG/WAV 合成器与离线 Mock 生产者
│   └── config.py / plan.py / capacity.py / revision.py / rework.py / artifacts.py
├── engine_plugins/                                        # 游戏引擎插件接口、注册中心与内置 web-canvas-ts 参考插件
├── plugins/engines/                                       # 外部引擎插件（godot4-2d / html5-web / _template 脚手架）
├── studio/ & studio_frontend/                             # 统一门户与反向代理桥接
├── frontend/ & deliberation_frontend/                     # 可视化控制台前端
├── examples/execution/                                    # 执行模板（template.yaml / xiyou.yaml / xiyou_v2_full.yaml）
├── fixtures/handoff/xiyou-nverguo/                        # 标准双版本交接包测试夹具（v1.0.0 与 v1.1.0）
├── tests/                                                 # 全量解耦验证测试集（8 个测试模块，45 项全绿）
│   ├── test_decoupled_architecture.py                     # 静态零跨层导入 + BOOTSTRAP/4工种/G4/E1_CONTROL/G3/合成器/回放器/反向代理
│   ├── test_execution_remote.py                           # 真实双进程 app.py (L2) ↔ execution_app.py (L3) HMAC v2 联调与防篡改
│   ├── test_orchestrator_v1.py / test_orchestrator_execution_bridge.py
│   ├── test_execution_pilot.py / test_execution_ai.py
│   └── test_deliberation_v2.py / test_studio_unified.py
└── docs/                                                  # 架构规范、契约文档与检查注册表
```

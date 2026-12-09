# 第二层编排器（Orchestrator）通俗详解与模块交互手册

> **给谁看**：给负责编排器开发、维护、联调或答辩汇报的同学。本文尽量用**人能直接看懂的大白话**讲清楚：编排器有哪些模块、每个模块干什么、谁和谁交互、背后的设计逻辑为什么这么写，以及所有专业术语到底是什么意思。
>
> **一句话概括编排器**：如果把整个游戏开发流水线比作一家自动化工厂，**第一层（讨论层）**是产品经理定下“做什么游戏（What）”，**第三层（执行层 / Worker）**是车间里的程序、文案、美术、音频工人，那么**第二层（编排器）**就是**厂长 + 排期员 + 安全门卫 + 质检总监 + 仓库管理员**——负责安检入库、排工期、派活、防工人互相改乱文件、组织双盲质检、管预算、并在需求变更时精准算出哪些要重做、哪些可以直接复用。

---

## 一、专业术语白话词典（先看懂这些词，后面一马平川）

| 术语 | 大白话解释 | 在编排器里的实际作用 |
| :--- | :--- | :--- |
| **交接包（Handoff Bundle）** | 第一层讨论定稿后打包封存的一整套需求文件（GDD、四张工种需求表、世界观档案、技术决策记录等） | 编排器的唯一合法输入；没经人类导演签字或内容被篡改就会被直接拒收 |
| **SHA-256 / 规范化哈希** | 给文件内容算出的唯一“数字指纹”；哪怕只改了一个字，指纹都会完全不同。文本文件会先去掉不可见的 UTF-8 BOM 头、把 Windows 换行 `\r\n` 统一转成 `\n`（LF）再算，叫“规范化” | 用来防止文件被悄悄篡改、确认版本是否真的变了、以及判断哪些旧产出可以直接复用 |
| **DAG（有向无环图）** | 用箭头把所有任务连成一张流程图，箭头表示“必须先做完 A 才能做 B”，且不允许兜圈子形成死循环 | 用来表达任务先后顺序：`TECH-001` → 四工种生产 → 模块联调 `INTEG` → 封版终验 `QA-FINAL` |
| **Kahn 拓扑排序** | 一种检查流程图有没有死循环、并按先后顺序把任务排成一列的经典算法 | 建图完成后立刻跑一遍，一旦发现“A 等 B、B 又等 A”的环路立刻报错拒收 |
| **CPM（关键路径法）与 Slack** | 计算整个项目最短需要多久完工的方法。**关键路径**是耗时最长、决定总工期的那条任务链；**Slack（浮动时间）**是某个非关键任务最多能拖延多久而不影响总工期 | 用来算项目真实进度，并决定优先派哪个任务（Slack 越小的越紧急、越先派单） |
| **沙箱 Git 与 Worktree（隔离工作树）** | 编排器在 `workspace/<项目名>/` 下单独建一个与本代码仓库完全隔离的 Git 仓库。每次派工人干活，都用 `git worktree` 临时检出一个独立副本目录（相当于给每个工人发一间独立隔间），干完验收通过再合并回主干 `main` | 多个 AI 工人同时写代码也不会互相覆盖；写坏了直接把隔间删掉，主工程干干净净 |
| **独占写域（Write Scope）** | 给每个任务划定的“只能在这个文件夹里写文件”的白名单边界（例如 `SYS-001` 只能改 `game/src/systems/sys-001/`） | 工人干完活一对比快照，发现改了别人目录的文件立刻拦截打回并留存补丁证据 |
| **L1 机械检查 / L2 独立 QA** | **L1** 是不花一分钱、不调大模型的纯脚本硬检查（查文件存在、哈希、尺寸、音长、削波、代码符号、场景回放）；**L2** 是换一个独立的 AI 审稿员读取真实产出文件审质量 | 贯彻“作者不能验自己”：L1 过不了直接打回，L2 发现写死作弊或违背世界观也打回 |
| **27 项检查注册表 & 6 字段证据** | 执行层与编排器共同定稿的一份 27 项质检清单（`docs/execution_checks.v1.yaml`）。每跑完一项检查都要记 6 个固定字段：`check_id / target / result / evidence / check_version / run_mode` | 统一质检口径，明确区分 `REAL`（真跑了）、`MOCK`（演示桩跑的）和 `NONE`（未运行），杜绝拿假演示冒充真通过 |
| **门禁（G1 ~ G4）** | 流程中必须由人类拍板签字才能继续的 4 道关卡：**G1** 确认技术栈、**G2** 处理任务异常/反打上游、**G3** 确认需求缺陷提变更单、**G4** 最终封版签字或退回返工 | 关键决策人类兜底，系统不设“自动跳过门禁”的后门 |
| **Delta RFC / 标脏 / 传递闭包** | 需求改版时只发变更包（Delta）。**标脏（Dirty）**指把受变更影响的任务标为“需要重做”；**传递闭包**指顺着箭头把它的所有下游也一起标脏（比如系统改了，依赖它的模块联调和终验也要重跑） | 避免每次改一点需求就整盘推倒重来，没受影响的旧产出 100% 保留复用 |
| **墓碑记录（Tombstone）** | 需求被废弃后，不直接物理删光，而是把旧产物移进 `archive/<版本>/` 归档，并在状态里记一条“何时废弃、归档在哪”的记录 | 保留完整历史审计轨迹，防止旧文件残留干扰新版本 |
| **RLock（可重入锁）与锁外 I/O** | 多线程防并发改乱数据的门锁；同一线程反复进门不会把自己锁死。**锁外 I/O**指把耗时长的网络请求或构建子进程放到门锁外面跑，只在实际改状态、合代码时短暂上锁 | 既保证数据绝不乱套，又不会因为某个 AI 调用耗时 60 秒就把整个网页控制台卡死 |
| **异步 Job 门面与侧车（Sidecar）** | 点击耗时操作（如运行构建冒烟）时，接口不傻等结果，立刻返回一个任务号 `job_id` 让后台跑，前端轮询进度。**侧车**指把这类临时运行状态存在独立的目录/内存里，不塞进核心 `SessionState` | 避免 HTTP 请求超时，同时不污染核心状态结构和交接摘要 |
| **预算预扣-核销（Reserve-Settle）** | 并发派出 3 个 AI 任务前，先把预计费用“冻结预扣”；干完后再按实际账单“多退少补”。超预算立刻暂停项目 | 防止几个并发任务同时起步、集体把项目预算打穿 |
| **E1 派单授权 / E8 技术接收与生效** | 编排器与第三层执行层对接的核心协议：**E1** 是编排器给执行层发“开工许可证”；**E8** 是执行层交货后，编排器先在隔离区验货（技术接收），再由人类批准并合入 Git 主干（里程碑生效），最后才放行下一组 | 保证执行层不能私自改主工程，每一批产物都必须经过隔离验货 + 人工批准才算正式生效 |
| **SSE（服务端推送事件）** | 后端主动把最新进度/日志一条条推给浏览器前端的长连接通道（比前端不停刷新更实时） | 网页工作台能实时看到 DAG 节点变色、日志滚动与告警弹窗 |

---

## 二、总的模块任务与交互全景图

下面这张总图展示**全部编排器模块的作用，以及它们彼此之间的交互方向和传递内容**（最右侧虚线框表示外部对接的第三层执行层，编排器只通过标准桥接与它对话）：

```mermaid
flowchart TB
    USER["人类导演 / 外部调用方"]
    L1PKG["外部输入: 第一层冻结交接包\n(manifest + GDD + 4张需求表 + Canon/ADR)"]

    subgraph M1["模块一: 启动入口、运行配置与数据模型"]
        APP["app.py\n启动入口: 加载配置与命令行参数"]
        CFG["orchestrator_runtime.yaml\n全局策略/并发/预算/联调契约配置"]
        SCH["schemas.py\n全局强类型数据模型与统一错误码"]
    end

    subgraph M9["模块九: HTTP/SSE 服务接口与可视化控制面"]
        FE["frontend/app.js\n7视图实时控制台: DAG/甘特/血缘/门禁/Delta"]
        SRV["server.py\nHTTP REST 接口 + 编排/执行双 SSE 推送"]
    end

    subgraph M2["模块二: 接入安检层 (Phase A)"]
        HL["handoff_loader.py\n解析交接包 + 算规范化哈希 + 物理隔离废案"]
        CV["contract_validator.py\nA-1~A-11 硬校验 + 判定 NEW/RESUME/UPGRADE"]
    end

    subgraph M3["模块三: 确定性规划与排期层 (Phase B & C)"]
        DAG["dag_builder.py\n展开4阶段任务DAG + Kahn拓扑判环"]
        EST["estimator.py\n工种x优先级基线估时 + 返工延期累加"]
        CPM["cpm.py\n算ES/EF/LS/LF/主关键路径 + 4级派单优先级"]
        TB["tech_bootstrap.py\n生成技术档案 + ST/EVT/IN契约 + 独占写域表"]
    end

    subgraph M4["模块四: 状态机、调度内核、异步门面与预算守卫 (Phase D)"]
        PFSM["project_fsm.py\n7态项目状态机合法迁移守卫"]
        ENG["engine.py (OrchestratorEngine)\n总控中枢: 门禁G1~G4 / 流式调度 / 三段式结算 / 桥接执行层"]
        JOB["job_runner.py (OrchestrationJobRunner)\n异步Job门面: step/wave/build_smoke 后台执行与互斥"]
        CP["context_packer.py\n按最小上下文原则裁剪打包 task_context.json"]
        BG["budget_guard.py\n并发预扣核销 + API指数退避 + 密钥正则脱敏"]
    end

    subgraph M5["模块五: 隔离工作区、沙箱 Git 与档案持久化层"]
        WM["workspace_manager.py\n建worktree隔间 + 越界检测 + 串行合并 + 生成汇总 + 构建冒烟"]
        GS["git_sandbox.py\n项目独立沙箱Git仓库: init/worktree/commit/rollback/tag"]
        SS["state_store.py\n原子落盘 session_state + 追加 events + 归档证据/日志/补丁"]
    end

    subgraph M6["模块六: 双盲质检与 27 项证据链层"]
        SR["verifier/scenario_runner.py\n独立QA写验收场景 + 真实桩/规则桩双通道回放"]
        V1["verifier/level1.py\n0-Token硬检查 + 输出6字段证据记录"]
        V2["verifier/level2_qa.py\n独立QA读实文件/视觉图审阅 + 原文引用防甩锅"]
        CRG["check_registry.py\n读27项注册表 + 生成项目检查配置 + 校验证据格式"]
    end

    subgraph M7["模块七: 热插拔工人适配层 (Workers)"]
        WR["workers/registry.py\n6工种零重启热切换 mock/api/cli"]
        WIMPL["mock_worker / api_worker / cli_worker\n具体干活产出代码/文本/SVG/WAV并计费"]
    end

    subgraph M8["模块八: 变更回流、Delta 升版与执行层契约桥接"]
        CRB["change_request.py\n导出 change_request.yaml 回流第一层"]
        DR["delta_reconciler.py\n排空在途 + 多维独立标脏 + 未变产物原样复用"]
        IC["integration_contract.py\n生成面向执行层的签发矩阵与联调契约描述符"]
    end

    subgraph EXT["外部对接: 第三层执行层 (只读边界)"]
        EXEC["execution*.py (ExecutionService)\n模板接管生产组 / E1~E12 / 共享目录双进程Spool"]
    end

    %% 模块一 & 模块九: 启动、前端与服务交互
    USER <-->|"操作界面"| FE
    FE <-->|"REST请求 / SSE实时流"| SRV
    APP -->|"读取配置"| CFG
    APP -->|"初始化引擎"| ENG
    APP -->|"挂载HTTP服务"| SRV
    SCH -.->|"统一数据模型与错误码"| ENG
    SRV <-->|"同步调用门禁/查询/控制"| ENG
    SRV <-->|"异步提交/轮询Job"| JOB
    JOB -->|"互斥校验后复用同步方法"| ENG

    %% 模块二 & 模块三: 接入与规划链路
    L1PKG -->|"只读目录"| HL
    HL -->|"HandoffBundle"| CV
    ENG -->|"加载与校验"| HL
    ENG -->|"门禁校验"| CV
    ENG -->|"建图"| DAG
    ENG -->|"估时"| EST
    ENG -->|"算关键路径与优先级"| CPM
    ENG -->|"生成技术契约与写域"| TB
    DAG -->|"Kahn判环复用"| CPM
    TB -->|"写域与场景目录规则"| DAG

    %% 模块四 & 模块五 & 模块七: 调度、工人与隔离链路
    ENG <-->|"校验7态迁移"| PFSM
    ENG <-->|"预扣/核销预算"| BG
    ENG -->|"裁剪最小上下文"| CP
    ENG -->|"按工种获取Worker"| WR
    WR -->|"实例化"| WIMPL
    ENG <-->|"建/清隔间、验越界、合并、构建冒烟"| WM
    WM <-->|"底层Git命令"| GS
    ENG <-->|"原子读写状态/事件/证据"| SS
    WM -->|"写补丁与构建日志"| SS
    BG -->|"落盘前脱敏"| SS

    %% 模块六: 质检与证据链路
    ENG -->|"先锁独立场景"| SR
    ENG -->|"持锁跑L1机械检查"| V1
    V1 -->|"调用场景回放"| SR
    CRG -->|"提供证据校验与27项配置"| V1
    ENG -->|"锁外跑L2独立审阅"| V2
    CRG -->|"生成项目检查配置"| IC

    %% 模块八 & 外部执行层: 变更与对接链路
    ENG -->|"G3导出变更单"| CRB
    CRB -->|"写CR文件与事件"| SS
    ENG -->|"新版交接包升版"| DR
    DR -->|"重算图/工期/CPM/契约"| DAG
    DR -->|"归档废弃目录"| WM
    DR -->|"落盘新状态"| SS
    ENG -->|"导出联调契约描述符"| IC
    ENG <-->|"同步E1授权/E8生效回执/G4打回"| EXEC
    EXEC -->|"复用上下文/L1/沙箱Git"| WM
    EXEC -->|"复用L1检查"| V1
```

---

## 三、模块交互关系速查表（谁找我、我找谁、传什么）

为了让你一眼看清任意单个模块的上下游，下表列出全部编排器核心模块的精确交互关系：

| 模块 | 谁调用它（上游） | 它调用谁（下游） | 交互传递的核心数据 |
| :--- | :--- | :--- | :--- |
| **`app.py`** | 命令行用户 | `engine.py`、`server.py`、`orchestrator_runtime.yaml` | 启动参数、配置字典、默认预载夹具路径 |
| **`server.py`** | 浏览器 `frontend/app.js`、外部 HTTP 客户端 | `engine.py`、`job_runner.py`、`state_store.py` | JSON 请求体、REST 响应、SSE 实时事件流 |
| **`handoff_loader.py`** | `engine.py` | `schemas.py` | 输入交接包目录 → 输出强类型 `HandoffBundle` 与规范化 SHA-256 |
| **`contract_validator.py`** | `engine.py` | `handoff_loader.py`、`schemas.py` | 输入 `HandoffBundle` + 旧会话 → 输出 `ValidationResult(NEW/RESUME/UPGRADE, warnings)` 或抛拒收错误码 |
| **`dag_builder.py`** | `engine.py`、`delta_reconciler.py`、`execution_plan.py` | `tech_bootstrap.py`、`schemas.py` | 输入 `HandoffBundle` → 输出无环 `TaskGraph(tasks, edges)` |
| **`estimator.py`** | `engine.py`、`delta_reconciler.py` | `schemas.py` | 原地填充 `estimate_hours / oversized / delay_hours` |
| **`cpm.py`** | `engine.py`、`delta_reconciler.py` | `dag_builder.py`、`schemas.py` | 原地回填 `es/ef/ls/lf/slack/resource_wait_hours`，输出 `CpmSummary` 与派单优先级键 |
| **`tech_bootstrap.py`** | `engine.py`、`dag_builder.py`、`delta_reconciler.py`、`workspace_manager.py` | `handoff_loader.py`、`schemas.py` | 输出 `TechProfile`、`StateEventsContract`、`AssetSchemasContract` 与独占写路径 |
| **`project_fsm.py`** | `engine.py`、`delta_reconciler.py` | `schemas.py` | 输入 `(当前项目态, 目标项目态)` → 返回合法新态或抛异常 |
| **`engine.py`** | `app.py`、`server.py`、`job_runner.py` | 几乎全部编排子模块 + `execution.py`（黑盒桥接） | 总控所有状态迁移、门禁决议、并发调度、三段式验收、构建冒烟、证据归档与执行层同步 |
| **`job_runner.py`** | `server.py`、`engine.py` | `engine.py`、`budget_guard.py`、`state_store.py` | 接收 `step/wave/build_smoke` → 返回 `job_id` 与状态，侧车持久化在 `orchestration_jobs/` |
| **`context_packer.py`** | `engine.py`、`execution*.py` | `schemas.py` | 输入任务+交接包+契约+前置产物 → 输出裁剪后的 `task_context.json` 字典 |
| **`budget_guard.py`** | `engine.py`、`state_store.py`、`api_worker.py`、`execution_capacity.py` | `schemas.py` | 预算预扣/核销布尔结论、退避重试封装、脱敏后的字符串/对象 |
| **`workspace_manager.py`** | `engine.py`、`delta_reconciler.py`、`execution_integration.py` | `git_sandbox.py`、`state_store.py`、`check_registry.py`、`handoff_loader.py` | 创建/清理 `AttemptWorkspace`、返回越界列表、`MergeResult`、`CheckEvidenceRecord` 与构建日志路径 |
| **`git_sandbox.py`** | `workspace_manager.py`、`engine.py`、`execution_integration.py` | 系统 `git` 命令、`state_store.py` | 执行仓库初始化、`worktree`、提交、回滚、打 Tag，返回 `GitCommitEntry` |
| **`state_store.py`** | `engine.py`、`workspace_manager.py`、`delta_reconciler.py`、`change_request.py` | `budget_guard.py`、`schemas.py` | 原子读写 `session_state.json`、`events.jsonl`、报告、补丁、CR 与 `evidence/` |
| **`verifier/scenario_runner.py`** | `engine.py`、`verifier/level1.py`、`execution*.py` | `tech_bootstrap.py`、`handoff_loader.py`、`api_worker.py` | 生成/校验 `scenario/v1`，返回 `(passed, errors, replay_evidence)` |
| **`verifier/level1.py`** | `engine.py`、`execution.py`、`execution_integration.py` | `scenario_runner.py`、`check_registry.py`、`workspace_manager.py` | 输出 `Level1Report`（含 6 字段 `check_records` 与 `manual_required`） |
| **`verifier/level2_qa.py`** | `engine.py` | `api_worker.py`、`schemas.py` | 读取工作区实文件/图片 → 输出 `Level2Report(PASS/FAIL, findings, suspect_upstream_task_id)` |
| **`check_registry.py`** | `engine.py`、`integration_contract.py`、`verifier/level1.py` | `docs/execution_checks.v1.yaml`（只读）、`handoff_loader.py` | 输出 27 项项目检查配置 `project_check_config/v1` 与 6 字段证据校验结果 |
| **`workers/registry.py` & 3 适配** | `engine.py` | 外部 LLM API / 本地 CLI / 离线 Mock 逻辑 | 消费 `task_context` + `attempt_dir` → 产出文件与 `WorkerResult(manifest, api_calls, cost)` |
| **`change_request.py`** | `engine.py` | `state_store.py`、`schemas.py` | 导出 `change_request.yaml` 并把关联未完成任务置为 `BLOCKED` |
| **`delta_reconciler.py`** | `engine.py` | `dag_builder`、`estimator`、`cpm`、`tech_bootstrap`、`workspace_manager`、`state_store`、`project_fsm` | 输入新旧交接包 → 输出 `DeltaReport`（复用/标脏/新增/废弃明细）并刷新 `SessionState` |
| **`integration_contract.py`** | `engine.py` | `check_registry.py`、`handoff_loader.py` | 输出带 `descriptor_sha256` 的 `orchestrator_execution_handoff/v1` 生产联调契约 |

---

## 四、六大核心运行逻辑（为什么这样设计？）

光看模块列表还不够，下面用人话讲透编排器最关键的 **6 套核心逻辑**，明白这 6 点就彻底掌握了编排器的精髓：

### 逻辑 1：一份交接包是怎么“安全入库并变成可执行计划”的？
1. **先安检，绝不先建状态**：调用 `load_project()` 时，先由 `handoff_loader.py` 解析并算哈希，再交给 `contract_validator.py` 跑 A-1~A-11 全部检查。只要有一项不通过（比如没签字、文件哈希不对、跨表引用了不存在的 `ST_*`），立刻抛错返回，本地磁盘一个文件夹都不会建。
2. **物理隔离废案**：第一层经常会顺带存一份 `memory/ideas_backlog.md`（被毙掉的脑洞）。`handoff_loader` 只记它的哈希，正文根本不读进内存，防止后面 AI 写代码时把废案偷偷做进游戏里。
3. **先画图排期，再过 G1 门禁**：项目新建后先处于 `LOADED`，编排器用纯代码 0-Token 跑完 `DagBuilder → Estimator → CPM → TechBootstrap`，然后停在 `AWAITING_TECH_CONFIRM`（**G1 门禁**）。这样人类导演在拍板技术栈之前，就能同时看到完整的任务图、关键路径和预计工期；改技术栈也不会浪费任何已经写出的代码。
4. **过 G1 后锁定契约**：人类点确认 G1，编排器立刻把 `tech_profile.yaml`、`state_events.json`（含 `ST_*/EVT_*/IN_*`）和 `asset_schemas.json` 写进项目沙箱 Git 的 `contracts/` 并提交，再把项目切到 `RUNNING`，第一个解锁执行 `TECH-001` 搭工程骨架。

### 逻辑 2：多个 AI 并发干活，为什么不会互相覆盖代码或把主工程写烂？
编排器靠的是**“三道物理隔离 + 主线程单写者合并”**：
1. **独立隔间（`git worktree`）**：每次派单，编排器以主分支 `main` 的最新提交为基线，在 `.orchestrator/<项目>/attempts/<任务>/<第几次>/` 下切出一份独立工作树。Worker 只能在自己的隔间里写文件，碰不到主工程。
2. **独占写域（按 `req_id` 分文件夹）**：`SYS-001` 只能改 `game/src/systems/sys-001/`，`NAR-001` 只能改 `game/data/narrative/nar-001/`，同工种并发任务的目录天然互不重叠。
3. **事后快照比对 + 串行合并**：Worker 干完后，`workspace_manager` 把隔间快照和开工前基线逐文件比对——只要动了独占目录之外哪怕一个文件，直接判 `WRITE_VIOLATION` 失败、导出补丁留证、销毁隔间。只有两级验收全通过，才由主线程持锁把独占目录拷进主工作区、由编排器统一重生成共享汇总文件 `game/src/generated/*.json`（避免并发抢改公共入口）、做构建冒烟并提交 Git。
4. **同复用组串行（C-1 规则）**：同一个 `reuse_group`（比如一套需要画风完全一致的差分立绘）的美术任务虽然没有硬依赖边，但调度器强制同一时刻最多只跑 1 个，等前一个合入后再把它的产物作为参考传给下一个。

### 逻辑 3：怎么保证质检客观，不让 AI“糊弄过关”或“甩锅给需求”？
编排器设计了**“三道防线”**：
1. **先锁独立验收场景**：在把 `SYS` 任务派给开发 Worker 之前，先由独立 QA 视角（只看需求卡、契约和 ADR，不看作者代码）生成 `scenario/v1` 验收场景并锁进主干，强制 100% 覆盖每条 `ac_id`。作者只能只读查看，不能改题。
2. **L1 零成本机械硬检查 + 27 项证据**：先跑 `level1.py`，把文件存在、哈希、写域、Schema、代码符号闭合、SVG/PNG 实际尺寸、WAV 全时长全声道削波、场景回放全部用确定性代码查一遍，并生成带 6 字段（含 `REAL / MOCK / NONE`）的结构化证据。机械检查没过，连 L2 的模型费都不会花，直接打回。
3. **L2 实文件审阅 + 原文引用防甩锅**：`level2_qa.py` 把隔间里的真实代码/文本和（可选）视觉图喂给独立 QA 模型审阅，终结“只看摘要盲审”。如果 QA 判“需求本身有缺陷（`REQUIREMENT_DEFECT`）”，代码会硬校验它给出的 `requirement_quote` 是不是逐字出现在交接包原文里——瞎编或找不到原文的，系统自动降级为“实现缺陷”打回重做，绝不允许甩锅。真正确认的需求缺陷才进 **G3 门禁**导出 `change_request.yaml` 回流第一层。
4. **联调反打上游**：如果 `INTEG` 或 `QA-FINAL` 在 L2 定位出根因是上游某个已入库零件有接口缺陷，会带着 `suspect_upstream_ids` 挂起进 **G2**，由人类一键把上游零件连同它的下游闭包一起打回返工（且严格受执行层冲突守卫保护）。

### 逻辑 4：真实 AI 调用和构建动辄几十秒，怎么做到既不死锁又不卡死网页？
编排器没有盲目拆出复杂的多把业务锁（那样容易在跨项目读取和主工作区操作时引发死锁），而是采用**“单锁护主干 + 耗时操作全放锁外 + 异步 Job 门面”**的简洁方案：
1. **三类慢 I/O 全在锁外跑**：
   - **Worker 执行**：在 `ThreadPoolExecutor` 里锁外并发跑，`start_auto_run` 用 `FIRST_COMPLETED` 谁先干完就立刻收割并补槽，快任务不用等慢任务；
   - **L2 独立 QA**：`_settle_worker_result()` 先持锁跑完 L1 并把任务标为 `WAITING_VERIFY`，随后**释放锁**跑可能耗时 90 秒的 L2 网络请求，回来再加锁核对任务状态与 `attempt_epoch` 没被中途取消/升版，再串行合入主工作区；
   - **隔离构建冒烟**：`run_project_build_smoke(target_commit=...)` 在独立临时 `worktree` 里**释放锁**执行构建和冒烟子进程并保存完整日志。
2. **异步 Job 门面（`job_runner.py`）**：对外保留旧的同步接口不变，同时提供 `POST /api/projects/{id}/control-jobs/{step|wave|build_smoke}` 立刻返回 `202` 与 `job_id`，后台复用原同步逻辑跑完后把结果存在独立的 `state_root/orchestration_jobs/` 侧车中，并通过单项目互斥防止同项目并发冲突。
3. **后台异常绝不静默消失**：后台线程发生未预期异常时，写结构化日志、更新独立内存侧车 `runtime_status` 并推送 `ORCHESTRATOR_ERROR` 事件，前端/运维随时能通过 `GET /runtime-status` 看见。

### 逻辑 5：需求升版（Delta RFC）时，怎么精准做到“最小重做、最大复用”？
当第一层交付新版交接包（如 `v1.0.0 → v1.1.0`）并附上 `diff_summary.yaml` 时，`delta_reconciler.py` 按 5 步执行：
1. **排空在途**：项目切入 `APPLYING_DELTA`，把正在跑的 `RUNNING / WAITING_VERIFY` 任务全部取消回 `READY`（不计失败、清零预留预算、删掉残留 `attempts/`），保证新旧版本不会混在一起提交。
2. **绝不盲信上游列表，多维独立标脏**：除了上游声明的 `added_ids / modified_ids`，编排器会自己独立对比 5 项变化：共享契约 `ST/EVT/IN` 变化、四工种上栏 `global_constraints` 哈希变化、新增或修改的 `ADR`、修改的 `Canon`、以及废弃需求所属的 `INTEG` 节点。只要发现上游标成 `unchanged` 但实际受影响的，以编排器核对结果为准并写 `CONSISTENCY_WARNING`。
3. **顺图求传递闭包**：从上述脏种子出发，沿着新 DAG 的依赖边往下推，把所有下游依赖（以及执行层需要按新规格重新取证的任务 `execution_reaccept`）全部加入脏集合。
4. **复用与归档**：不在脏集合内且原状态为 `SUCCEEDED` 的任务，100% 保留原有产物、哈希和提交记录（标 `REUSED` 并统计省下的工时）；脏任务重置为 `PENDING` 并递增 `attempt_epoch`；废弃需求移进 `archive/<新版本>/` 并记入 `tombstones`。
5. **收尾回归**：清空当前 `qa_final_report_ref`（历史报告仍保留在归档目录），Tier C 核心变更回到 G1 重定技术栈，Tier A/B 直接回到 `RUNNING` 继续跑。

### 逻辑 6：编排器如何与第三层执行层安全对接、各自守住边界？
编排器通过 [integration_contract.py](file:///c:/Users/disci/Desktop/RJGC-agent/orchestrator/integration_contract.py)、[check_registry.py](file:///c:/Users/disci/Desktop/RJGC-agent/orchestrator/check_registry.py) 和 [engine.py](file:///c:/Users/disci/Desktop/RJGC-agent/orchestrator/engine.py) 守住四条联调铁律：
1. **明确签发权与契约导出**：通过 `GET /handoff-contract`、`GET /baseline`、`GET /checks/config` 统一向执行层提供项目 ID、规格版本、图修订、技术契约、源任务写域上限、组与检查点映射、27 项项目检查配置以及 E1/E8/INTEG/QA-FINAL/G4 签发权矩阵（E1 派单授权、E8 技术接收、E8 里程碑生效均由编排端签发）。
2. **调度互不抢任务**：编排器在每次派单前先调用 `_sync_execution()` 拿到执行层已接管的任务集合 `owned_ids`，编排调度循环自动跳过这些任务；反过来，当执行层完成 E8 技术接收、经人类批准并 fast-forward 合入 Git `main` 生效（`MILESTONE_ACTIVE`）后，`_sync_execution()` 自动把这些源任务投影为 `SUCCEEDED` 并记入 `git_commits`，从而自然解锁编排器下游的 `INTEG` 和 `QA-FINAL`。
3. **防越权双守卫**：
   - 编排端的 **G2 反打上游 / 跳过** 禁止直接修改执行层已接管任务或重置 `TECH-001` 基线（必须走执行层里程碑打回或 G4 退回流程）；
   - 双进程试点下的 **远端执行角色（`role == "execution"`）** 被禁止调用编排端的门禁、调度、控制、异步 Job、变更单和构建冒烟接口。
4. **G4 保留终审否决权**：E7 终验、E8 技术接收和里程碑生效都不能替代 `QA-FINAL` 与 **G4**；`QA-FINAL` 完成后自动把完整 `QA_FINAL_REPORT` 归档至 `.orchestrator/<项目>/evidence/QA_FINAL_REPORT/`，G4 签字前强制核验 `QA-FINAL` 与全部执行层接管任务已生效，G4 打回则通过 `execution.reject_release()` 撤销旧交付资格并保留 Git 历史。

---

## 五、逐模块详细拆解（模块一 ~ 模块九）

前面先用总图和 6 条主逻辑把整体串起来了；下面按 **模块一到模块九** 逐个拆开，讲清每个模块里包含哪些文件、分别干什么、怎么跟上下游交互、以及内部代码到底是怎么把这件事做出来的。

### 模块一：启动入口、运行配置与数据模型
> 包含文件：`app.py`、`orchestrator_runtime.yaml`、`orchestrator/schemas.py`

1. **`app.py`（总开关 / 启动入口）**
   - **作用**：命令行启动编排器的唯一入口，负责把配置文件、命令行参数（如 `--mock` 离线演示、`--execution-template` 执行模板、`--handoff` 指定交接包）组装好，拉起核心引擎和网页服务器。
   - **怎么实现**：读取 `orchestrator_runtime.yaml`，按参数覆盖 `execution_demo` / `execution_templates`；如果配置了双进程远程试点 `execution_remote`，代码会硬拦截非本机地址（只允许监听 `127.0.0.1` 或 `localhost`），防止把共享目录通道暴露出去。启动时如果本地还没有项目，会自动预加载内置的西游夹具，方便打开网页直接演示。
2. **`orchestrator_runtime.yaml`（厂规配置表）**
   - **作用**：集中存放所有可调规则，不用改代码就能调整运行策略。
   - **怎么实现**：分成 7 大配置段——各工种并发槽数量（如程序最多同时跑 2 个、主程 1 个）、6 工种 Worker 默认跑 `api` 还是 `cli`、重试上限与人工抽检工种、项目总费用/调用次数上限、CLI 允许透传的环境变量白名单和密钥脱敏正则、工时基线表，以及 `execution_integration`（专门定义和执行层联调的签发权矩阵、16 MiB 消息上限、48 小时待批提醒 / 30 分钟判责异议 / 72 小时冻结参数、27 项检查配置）。
3. **`orchestrator/schemas.py`（全系统统一表格模板）**
   - **作用**：用 Pydantic 给编排器里所有进出数据立规矩，字段名不对、类型错了或者多塞了未知字段，一进门就报错。
   - **怎么实现**：
     - 上游第一层交接包的模型全部设了 `extra="forbid"`（禁止私自夹带未声明字段），同时通过可选字段向下兼容 `v1.0 ~ v1.2`；
     - 固化两套状态枚举：项目级 7 个状态（`ProjectState`）和任务级 9 个状态（`TaskStatus`）；
     - 固化 `CheckEvidenceRecord`（27 项质检注册表的 6 个必填字段）、`BudgetState`（已用 + 预扣预算）和 `SessionState`（整套项目运行态），并定义统一异常 `OrchestratorError(code, message, details)`，让前后端错误码完全对齐。

---

### 模块二：接入安检层（Phase A）
> 包含文件：`orchestrator/handoff_loader.py`、`orchestrator/contract_validator.py`

1. **`handoff_loader.py`（收货拆箱员）**
   - **作用**：只读打开第一层交接包目录，把 JSON / YAML / Markdown 解析成强类型对象，计算统一数字指纹（SHA-256），并把废案文件物理隔离开。
   - **怎么实现**：
     - 写了一套全仓库共用的规范化字节函数 `canonical_content_bytes()`：凡是受管文本文件（`.md / .yaml / .yml / .json / .txt`），一律先剥掉 UTF-8 BOM 头、再把换行统一转成 `\n` 后算 SHA-256；图片/音频等二进制文件按原始字节算。这样 Windows 和 Linux 算出的哈希完全一致；
     - 遇到 `memory/ideas_backlog.md`（讨论层被淘汰的脑洞），只算它的哈希留作审计，**正文绝不读进内存**，确保后面的 AI 物理上不可能看到废案；
     - 把正规的 GDD、四张需求表、Canon、ADR 原文汇集到 `raw_searchable_texts`，专门留给后面的 L2 质检用来防甩锅。
2. **`contract_validator.py`（入库安检门）**
   - **作用**：逐条跑 A-1 ~ A-11 共 11 项硬校验，任何一项不过就当场拒收，磁盘上不留任何垃圾状态。
   - **怎么实现**：
     - 按顺序核查：契约版本号对不对 → 人类导演是不是 `APPROVED` 签字了 → 上游拦截器是不是全通过 → `manifest.files` 里每个文件是不是都在且哈希对得上 → 整包重算的 `canonical_sha256` 对不对 → 体量档位合不合法 → 全部 `req_id` 有没有重名、三张表现表引用的 `ST_* / EVT_* / canon_refs` 在系统表和世界观表里是不是都声明过；
     - 最后对照本地已有会话自动判断这次加载是 **新项目（`NEW`）**、**断点续跑（`RESUME`，同版本同哈希）** 还是 **增量升版（`UPGRADE`，`parent_version` 刚好接上当前版本且带 `diff_summary.yaml`）**；如果版本号一样但内容被改了，直接抛 `ERR_SAME_VERSION_DIFFERENT_CONTENT` 拒绝覆盖。

---

### 模块三：确定性规划与排期层（Phase B & C）
> 包含文件：`orchestrator/dag_builder.py`、`orchestrator/estimator.py`、`orchestrator/cpm.py`、`orchestrator/tech_bootstrap.py`

1. **`dag_builder.py`（流程图自动绘制员）**
   - **作用**：不调大模型、纯代码把四张需求表和模块清单变成一张 4 阶段任务依赖图（DAG），并检查有没有死循环。
   - **怎么实现**：固定建出 4 层节点——第 1 层 `TECH-001`（搭骨架）→ 第 2 层所有生产任务（ID 直接沿用需求编号 `SYS-001 / NAR-001 / ART-001 / AUD-001`，不拆不合，方便后面升版精准对号入座）→ 第 3 层按模块建 `INTEG-GDD-Mxx`（模块联调）→ 第 4 层 `QA-FINAL`（全项目封版终验）。连完边立刻跑 **Kahn 拓扑排序**，如果排序结果节点数少于总节点数，说明图里有环，立即抛 `ERR_DAG_CYCLE`。
2. **`estimator.py`（工期估算员）**
   - **作用**：第一层需求卡没有写工时，这里用确定性规则给每个任务估出计划工时，并在任务失败返工时自动累加延期。
   - **怎么实现**：按 `工种 × 优先级(P0/P1/P2)` 查基线表（例如 `SYS P0=6h`、`NAR P0=4h`），模块联调按“模块下子任务数量 × 单任务联调系数”算；超过阈值（默认 16h）打上 `oversized=True` 提醒人类；每次任务以 `FAILED` 结束时调用 `add_rework_delay()` 追加 `0.5 × 原始工时` 的延期（取消不算延期）。
3. **`cpm.py`（关键路径与优先级调度计算器）**
   - **作用**：算出整个项目最短工期、谁在关键路径上、真实的完成百分比，以及多个任务同时就绪时先派谁。
   - **怎么实现**：
     - 先按拓扑序正推每个任务的最早开始/结束时间（`ES / EF`），最大 `EF` 就是项目总工期；再逆序推最晚开始/结束时间（`LS / LF`），`LS - ES` 就是浮动时间 `slack`，`slack == 0` 的就是关键任务；
     - 为了避免“两条并行关键路径把总工期重复加两遍”的经典坑，`_select_main_critical_path()` 用记忆化 DFS 按固定规则选出唯一一条主关键路径作分母；
     - 进度算双口径（主关键路径完成率 + 全图完成率），跳过（`SKIPPED`）的任务不计入已完成分子，防止刷假进度；
     - 额外模拟并发槽和同复用组串行引起的排队等待，单独记在 `resource_wait_hours` 里画甘特图，不污染理论 `slack`；派单优先级依次比 `(slack小优先, P0>P1>P2, 主导支柱顺序, task_id字典序)`。
4. **`tech_bootstrap.py`（技术契约与地盘划分器）**
   - **作用**：在开工前把“代码怎么对齐、数据长什么样、谁能写哪个目录”全部定死。
   - **怎么实现**：
     - `propose_tech_profile()` 生成技术栈与构建/测试/回放命令提案（交给 G1 确认）；
     - `build_state_events_contract()` 自动抽取系统表所有 `ST_* / EVT_*`，扫描四表补全引用关系，并把自然语言玩家操作映射成规范的 `IN_*` 标识（升版时优先沿用旧 ID）；
     - `build_asset_schemas_contract()` 固化台词、美术、音频索引表的必填字段；
     - `get_task_writable_paths()` 按 `req_id` 小写划出互不重叠的独占写目录，同时声明 `game/src/generated/` 只能由编排器统一生成。

---

### 模块四：状态机、调度内核、异步门面与预算守卫（Phase D）
> 包含文件：`orchestrator/project_fsm.py`、`orchestrator/engine.py`、`orchestrator/job_runner.py`、`orchestrator/context_packer.py`、`orchestrator/budget_guard.py`

1. **`project_fsm.py`（项目状态交通灯）**
   - **作用**：确保整个项目只能在合法的状态之间切换（例如不能还没过 G1 就直接 `RELEASED`）。
   - **怎么实现**：用白名单字典 `VALID_PROJECT_TRANSITIONS` 明确列出每个状态允许去往哪些下一状态，每次切状态调用 `transition_project_state()` 校验。
2. **`engine.py`（`OrchestratorEngine` 编排总控大脑）**
   - **作用**：把所有子模块串成一条可运行、可恢复、可审计的流水线，管着 G1~G4 门禁、流式并发调度、三段式验收合并、崩溃恢复、血缘追溯、运行态告警和执行层同步。
   - **怎么实现**：
     - **单锁护主干 + 耗时 I/O 全在锁外**：用一把 `self._lock` 保护内存状态和主工作区写操作，而三大慢操作全部放锁外执行——Worker 在线程池里锁外并发跑（`start_auto_run` 用 `FIRST_COMPLETED` 谁先完就先收割补槽，不让快任务干等慢任务）；L2 独立 QA 走 `_settle_worker_result()` 三段式结算（持锁跑 L1 → **释放锁跑可能耗时 90 秒的 L2 网络审阅** → 重新加锁确认任务未被取消/升版后再合并入库）；隔离构建冒烟也在临时 `worktree` 内锁外跑子进程；
     - **四道零绕过门禁（G1~G4）**：G1 锁定契约提交主干；G2 负责任务重试/改派/重写场景/抽检/跳过以及联调反打上游（且硬拦截执行层已接管任务与 `TECH-001` 基线）；G3 导出需求变更单；G4 封版前核对 `QA-FINAL` 与全部执行层任务均已生效后打 Tag，打回时调用执行层 `reject_release()` 撤销旧回执并清空活跃报告引用；
     - **故障可见性**：后台线程异常统一走 `_record_runtime_error()` 记入标准日志、独立内存侧车 `self._runtime_status` 并推送 `ORCHESTRATOR_ERROR` 事件，不再静默吞错。
3. **`job_runner.py`（`OrchestrationJobRunner` 异步任务门面）**
   - **作用**：把耗时的 `step / wave / build_smoke` 包装成非阻塞异步任务，调用方立刻拿到 `job_id` 轮询，不卡 HTTP 连接。
   - **怎么实现**：在独立线程池运行，任务体直接调用现有的 `control("step")` / `run_wave()` / `run_project_build_smoke()`，确保结果与同步路径 100% 一致；状态持久化在独立侧车目录 `state_root/orchestration_jobs/`（不碰 `SessionState` 和 `execution.sqlite3`）；入队前先同步拦截远端执行端角色和同项目并发调度冲突（返回 `409`）。
4. **`context_packer.py`（最小上下文打包员）**
   - **作用**：只给工人发“干好当前这一件活所需的最小资料”，绝不把全项目历史塞爆上下文。
   - **怎么实现**：按任务类型精准拼装 `task_context.json`：本条需求卡 + 本工种全局约束 + 涉及到的状态/事件/输入子集 + 对应资产 Schema + 命中的 Canon/ADR + 同复用组已完成参考 + 只读场景 + 独占写域 + 历史失败摘要与人工指导。
5. **`budget_guard.py`（财务总监 + 安全脱敏员）**
   - **作用**：防并发超预算、网络抖动退避重试、以及防止 API Key 泄露进日志。
   - **怎么实现**：并发派单前 `reserve_dispatch()` 预扣额度，干完后 `settle_dispatch()` 按真实账单核销，一旦超限拒绝合入并把项目切 `PAUSED`；`call_with_backoff()` 对 429/5xx/超时做 `base × 2^n` 指数退避（不计任务失败）；`redact_text / redact_obj` 在任何状态或日志落盘前用正则把密钥打码。

---

### 模块五：隔离工作区、沙箱 Git 与档案持久化层
> 包含文件：`orchestrator/workspace_manager.py`、`orchestrator/git_sandbox.py`、`orchestrator/state_store.py`

1. **`workspace_manager.py`（车间与仓库总管）**
   - **作用**：管隔离隔间的创建销毁、事后越界审计、主干串行合并、公共汇总文件生成以及真实构建冒烟执行。
   - **怎么实现**：
     - 开工前用 `git worktree` 切出独立隔间并拍全文件 SHA-256 基线快照；完工后比对前后快照，用分段路径校验 `is_path_allowed()` 抓出任何越界改动并保存 `.patch`；
     - 验收通过后把独占目录拷进主工作区，由编排器统一扫描各子目录索引生成 `game/src/generated/*.json`（彻底消除多个任务抢改同一入口文件的冲突）；
     - `run_build_and_smoke()` 自动识别 `game/package.json` 或根 `package.json`，在真实模式或显式触发时顺序跑构建与冒烟并把完整日志归档到 `.orchestrator/<项目>/evidence/logs/`（Mock 模式如实记 `NOT_RUN + NONE`，绝不造假）；构建失败立即调用 `git.rollback_uncommitted()` 还原主干。
2. **`git_sandbox.py`（独立沙箱 Git 封装）**
   - **作用**：让每个游戏项目在 `workspace/<项目>/` 下拥有自己独立的 Git 仓库，和编排器自身代码库彻底隔开。
   - **怎么实现**：通过 `subprocess` 封装 `git init -b main`、`worktree add/remove/prune`、`add -A && commit`、`reset --hard && clean -fd` 回滚以及 `tag -f spec/<版本>` 封版打标。
3. **`state_store.py`（崩溃安全档案室）**
   - **作用**：保存项目状态、审计事件流、每次尝试的上下文/报告/补丁、变更单以及所有质检证据与日志。
   - **怎么实现**：所有关键文件均通过 `atomic_write_text()` 按“写同目录临时文件 → `flush + fsync` → `os.replace` 原子替换”落盘，断电也不会把 `session_state.json` 写残；事件流采用单调递增 `seq` 只追加写入 `events.jsonl`；全部归档放在 `.orchestrator/<项目>/` 下，绝不弄脏项目 Git 工作区。

---

### 模块六：双盲质检与 27 项证据链层
> 包含文件：`orchestrator/verifier/scenario_runner.py`、`orchestrator/verifier/level1.py`、`orchestrator/verifier/level2_qa.py`、`orchestrator/check_registry.py`

1. **`verifier/scenario_runner.py`（独立出题官与回放器）**
   - **作用**：给系统任务独立编写可机读验收场景，并在测试或联调时回放验证。
   - **怎么实现**：`author_scenarios_for_sys()` 只看需求卡、契约和 ADR（看不到作者代码），生成 `scenario/v1` 并由 `validate_scenarios()` 强制验证覆盖全部 `ac_id` 且无契约外符号；`run_scenarios_replay_with_evidence()` 支持真实外部命令桩（`run_mode="REAL"` + 日志）和离线数据驱动/规则桩（`run_mode="MOCK"`），输出带 `scenario_bundle_sha256` 和覆盖率的结构化证据。
2. **`verifier/level1.py`（L1 机械质检员）**
   - **作用**：0-Token 做所有能用程序精确判断的硬检查，并按 27 项注册表输出标准 6 字段证据。
   - **怎么实现**：通用检查文件存在/哈希/写域；程序查 `ST_/EVT_/IN_` 契约闭合 + 单任务场景回放；叙事查 Schema/字数上限/禁用字面/状态事件覆盖；美术查 Schema/引用越界/头格式/PNG IHDR 与 SVG 实际尺寸/矢量色板阻断（位图仅作证据）/复用组基准一致；音频查 WAV 解码/时长误差/全时长全声道削波；联调与终验分别复跑模块和全项目场景并标记缺失的非功能探针；最后用 `VERIFY.EVIDENCE.COMPLETE` 自检所有记录格式。
3. **`verifier/level2_qa.py`（L2 独立审稿专家）**
   - **作用**：在 L1 过关后，由独立 QA 审阅产出内容质量、风格与需求符合度。
   - **怎么实现**：`collect_artifact_excerpts()` 直接从隔间读取真实代码/文本/SVG 正文，视觉开启时附带图片 Base64；`_normalize_findings()` 强制核验 `REQUIREMENT_DEFECT` 的原文引用是否逐字存在于交接包（防甩锅），并支持联调/终验将根因归到具体上游任务 `suspect_upstream_task_id`；`should_require_spot_check()` 按配置触发人类抽检。
4. **`check_registry.py`（27 项检查注册表适配器）**
   - **作用**：只读加载执行层定稿的 `docs/execution_checks.v1.yaml`，把它变成当前项目可直接落地的检查配置和证据校验器。
   - **怎么实现**：结合项目四张需求表与 `tech_profile` 推导出 27 项各自的适用性、具体阈值、构建/冒烟命令、场景来源、证据归档目录以及 `E8 / INTEG / QA-FINAL / G4` 责任人；`validate_evidence_record()` 强制校验 6 字段齐全和 `result` / `run_mode` 逻辑自洽。

---

### 模块七：热插拔工人适配层（Workers）
> 包含文件：`orchestrator/workers/registry.py`、`mock_worker.py`、`api_worker.py`、`cli_worker.py`

1. **`workers/registry.py`（工人调度登记处）**
   - **作用**：管理 6 大工种（主程、系统、叙事、美术、音频、QA）的模型与运行模式，支持在界面上改完配置不重启立刻生效。
   - **怎么实现**：把运行期设置持久化在 `.orchestrator/_runtime_settings.json`，每次 `build_worker()` 前热读磁盘配置，并暴露 `test_connection()` 探测各模型或本地 CLI 是否连通。
2. **`mock_worker.py` / `api_worker.py` / `cli_worker.py`（三类工人适配器）**
   - **`mock_worker.py`**：秒级离线生成完全符合 L1 规则的占位代码/YAML/SVG/WAV，并支持通过故障注入模拟越界写入、崩溃、场景争议和预算激增，专门用于自动化单测和无 Key 演示。
   - **`api_worker.py`**：原生支持 OpenAI 兼容、Google Gemini 和 Anthropic 三种协议，按三家返回的真实 Token 和缓存命中精确算钱；只让模型输出 JSON 文件清单，由编排器做安全校验后落盘。
   - **`cli_worker.py`**：跨平台查找并拉起本机 `codex-cli / claude-cli / gemini-cli`，通过白名单环境变量隔离无关密钥，超时自动杀进程并回收产出清单。

---

### 模块八：变更回流、Delta 升版与执行层契约桥接
> 包含文件：`orchestrator/change_request.py`、`orchestrator/delta_reconciler.py`、`orchestrator/integration_contract.py`

1. **`change_request.py`（需求返修单生成器）**
   - **作用**：当 G3 或人工确认需求本身有问题时，生成标准 `change_request.yaml` 退回第一层讨论层修改。
   - **怎么实现**：按日期生成编号 `CR-YYYYMMDD-NN` 写盘，把受影响的未完成任务置为 `BLOCKED` 等待新版交接包，并写 `CHANGE_REQUEST_EXPORTED` 事件。
2. **`delta_reconciler.py`（增量升版重排引擎）**
   - **作用**：消费新版交接包和 `diff_summary.yaml`，只重跑受影响的任务闭包，最大程度保住已完成产出。
   - **怎么实现**：切入 `APPLYING_DELTA` 排空在途任务 → 独立核对契约、全局约束哈希、ADR、Canon 和废弃项关联模块（不盲信上游列表）→ 计算新 DAG 下游脏闭包（含执行层需重新取证节点）→ 未脏的 `SUCCEEDED` 产物 100% 沿用旧哈希与提交，废弃项归档进 `archive/<新版本>/` 并记墓碑、清空当前 `qa_final_report_ref` → Tier C 回 G1，Tier A/B 回 `RUNNING`。
3. **`integration_contract.py`（面向执行层的生产联调契约导出器）**
   - **作用**：把编排器要交付给执行层的全部对齐信息（签发权矩阵、项目输入、写域上限、组与检查点映射、Git 基线、27 项检查配置、传输/ACK/换版/拆包策略、48h/30min/72h 非阻塞参数）打包成带确定性摘要 `descriptor_sha256` 的 `orchestrator_execution_handoff/v1` 文档，供 `GET /handoff-contract` 核对。

---

### 模块九：HTTP/SSE 服务接口与可视化控制面
> 包含文件：`orchestrator/server.py`、`frontend/app.js`

1. **`server.py`（对外服务网关）**
   - **作用**：基于 Python 标准库 `ThreadingHTTPServer` 对外提供全部编排、联调、异步 Job 与实时事件推送接口。
   - **怎么实现**：静态托管 `frontend/` 页面；统一把 `OrchestratorError` 转成结构化 JSON 与标准状态码（如找不到资源 `404`、执行或 Job 冲突 `409`、异步受理 `202`）；通过 `/events/stream` 维护每个订阅者的内存队列，支持 `Last-Event-ID` 断线续推与 15 秒心跳保活。
2. **`frontend/app.js`（7 视图实时控制台）**
   - **作用**：把枯燥的后端状态变成人类导演一眼能看懂、能点选操作的实时牌桌看板。
   - **怎么实现**：订阅 SSE 事件流实时刷新 7 大视图——4 阶段×6 工种正交总线 DAG、带返工延期与资源等待段的 CPM 甘特图、全链血缘与故障注入抽屉、G1~G4 人类门禁操作栏（含联调反打上游）、Delta 增量对比视图、预算/沙箱 Git/并发槽监控视图，以及无缝挂载执行层看板页签。

---

## 六、端到端状态流转速览

```mermaid
stateDiagram-v2
    [*] --> LOADED: load_project() 通过 A-1~A-11 校验
    LOADED --> AWAITING_TECH_CONFIRM: 建图 + 估时 + CPM + 技术档案提案
    AWAITING_TECH_CONFIRM --> RUNNING: 人类确认 G1 (锁定契约并提交Git)
    RUNNING --> PAUSED: 人工暂停 / 预算耗尽熔断
    PAUSED --> RUNNING: 恢复运行
    RUNNING --> AWAITING_RELEASE: QA-FINAL 全量复跑通过并归档报告
    AWAITING_RELEASE --> RELEASED: 人类 G4 封版签字 (打 spec/<版本> 标签)
    AWAITING_RELEASE --> RUNNING: 人类 G4 退回任务 (撤销受影响回执并重跑闭包)
    RUNNING --> APPLYING_DELTA: 加载新版 Delta 交接包
    PAUSED --> APPLYING_DELTA: 加载新版 Delta 交接包
    AWAITING_RELEASE --> APPLYING_DELTA: 加载新版 Delta 交接包
    RELEASED --> APPLYING_DELTA: 加载新版 Delta 交接包
    APPLYING_DELTA --> AWAITING_TECH_CONFIRM: Tier C 变更需重过 G1
    APPLYING_DELTA --> RUNNING: Tier A / Tier B 增量标脏完成
```

---

## 七、常用 REST 接口速查（按用途分类）

| 分类 | 接口 | 作用 |
| :--- | :--- | :--- |
| **项目与图谱** | `GET /api/projects`、`POST /api/projects/load`、`GET /api/projects/{id}/{session\|graph\|tasks/{tid}\|trace/{tid}}` | 加载/升版项目、查会话态、任务图、单任务详情与全链血缘 |
| **人类门禁与变更** | `POST /api/projects/{id}/gates/{G1..G4}/decision`、`POST /api/projects/{id}/change-requests` | 执行 G1~G4 人类决议、导出标准 `change_request.yaml` |
| **同步与异步控制** | `POST /api/projects/{id}/control/{pause\|resume\|cancel_running\|step\|auto_start}`、`POST /api/projects/{id}/wave`<br>`POST /api/projects/{id}/control-jobs/{step\|wave\|build_smoke}`、`GET /api/projects/{id}/control-jobs[/{job_id}]`、`GET /api/projects/{id}/runtime-status` | 同步或非阻塞异步推进调度与构建冒烟，查询后台运行态与错误侧车 |
| **执行层联调与证据** | `GET /api/projects/{id}/handoff-contract`、`GET /api/projects/{id}/baseline`、`GET /api/projects/{id}/checks/config`、`POST /api/projects/{id}/checks/build-smoke`、`GET /api/projects/{id}/evidence` | 导出联调契约与签发矩阵、查隔离 Git 基线、27 项检查配置、跑构建冒烟并查归档证据 |
| **实时推送与热配置** | `GET /api/projects/{id}/events[/stream]`、`GET/POST /api/settings/workers`、`POST /api/settings/workers/test` | 订阅 SSE 实时事件流、零重启切换 6 工种模型与连通性探测 |

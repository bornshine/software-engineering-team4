# AGENTS.md — 项目现状与协作规矩（给组内 AI 与成员）

> 最后更新：2026-12-29（**组内实测联调全量修复批次（基于 `new-SE@a11428b`）：① 三层 LLM 流式传输与能力协商统一收口至共享底座 `se_llm/http_client.py`（空闲超时/总墙钟护栏/能力探测与参数自适应/跨层并发信号量/本地代理绕过/退避退火），并修复 `run_all.py` 默认多项目 `http` 模式绑定与派发日志可视化；② 验收场景与联调语义防冲突：`se_contracts/templates/scenario_replay.mjs` 补齐 `events_exclude` 负向判定与已有工作区受管脚本自动刷新，`scenario_runner.py` 增加 G2 场景 vs AC 语义冲突自审；③ A+B 实测阻断缺陷清零（`verify_playability` 默认开启与 7 项 Edge 硬门、Godot 中文字体回退、L3 跨家族/熔断/返工/升级/QA-FINAL 与 build/seam/playwindow 修复）；④ 补齐人类必需 UI 操作面板（`WAITING_DISPOSITION` 人工裁决、G2 场景预览与批准、CCR 驳回/独立复核及 `policy_disabled` 中文文案、L2 门禁与 L3/Studio 实时执行态）；⑤ 修复《月港引航》与《点击红方块》联调遗留真 Bug（跨组 `autorun_wave` 并发锁冲突误判 `REJECT`、`inject_event` 审校边界与 HTML5 fallback 回放误报、`REPAIR.PATCH.v1` 自相矛盾提示词与首轮格式纠正重试）；⑥ 已通过全部回归验证（4 批共 697 项 Python 单测/E2E 含真 Edge 浏览器测试全部 PASS，5 套前端 JS 测试与 `node --check` 全绿）**；此前同日完成 **长会话交接沉淀与批次（基于 `new-SE@725af4d`）：① 三层项目真相源（`L1∪L2∪L3`）+ Studio 顶栏唯一切换/徽章绑定当前项目/未到达层清场空态；② DAG `force=true` 真重规划 + G2/派发后锁定 + 封死旧存档 `fallback: deterministic` 回灌 + 架构师提示词强制垂直可玩切片；③ L2 `control(step)` 自动 `receive_e8_package` 结算解锁下一波 + 网页「开始制作」直连 L3 `/execution/autorun_wave` + 持续自动制作 + 取消 L2 重复 `human_spot_check`；④ `INTEG-RUNTIME` 返工带被拒版本原文并走增量补丁合并 + `rule_runtime` 接口契约与只读原文入上下文 + 36,000 字推理护栏与长度截断快速切模；⑤ 测试强制临时 `SE_MODEL_POOL_PATH` 隔离；本次规范沉淀实跑 33 项 Python + 4 套前端 JS 全绿；`proj-df2bf6` 实测 6/6 组 17/17 任务合流但 `l3_state=COLLECTING`，尚未 QA-FINAL/RELEASED**；此前 2026-12-28 完成 **P0 组内实测反馈紧急修复：① 平台受管运行时文件（`game/tools/rule_runtime.mjs` / `rule_runtime.gd`、`game/src/platform/*`）归属白名单补齐（`execution_plane/total_verify.py` + `release_evidence.py`），根治 `TECH-001` 总合流 `unattributed_candidate_change` 误拒；② L3 人工触发强制返工（`force_rework_pending=True` + `reset_retries=True`）贯通后端 `execution_plane/server.py` 与 Studio/L3 两个自动返工按钮，修复点击返工 0 新事件卡 0/16；③ L3 视觉加载态与实时执行态（顶栏流动条 / 首屏骨架卡 / 脉冲+秒表横幅 / 按钮局部 spinner + 后端 `busy`/`active_autoruns`）；④ L3 加载提速（`EXECUTION_ENTRY` 极速直连首屏 + `refreshAux` 非阻塞后台刷新）及未入 L3（404 `ERR_PROJECT_NOT_FOUND` 或 0 组待派发）改为 Quiet Card Table 柔和引导卡消除误报红框；⑤ 含同库 Step 2 空骨架自修与统一中文错误字典 `se_contracts/error_catalog.py`；全量 L0 门禁 164/164 PASS / 1,526 ran / 0 failures / 0 errors + 4 套前端 JS 测试全绿**。此前已完成 L3 三档切片检验与去形式主义大改 + `EnginePlugin` 双引擎解耦 + 平台级 0-Token 22.05kHz 复古多音色音频合成器 + `rule_runtime.mjs` 真 `dtMs/on_tick` 推进与 `html5_media_runtime.mjs` + 无头 Edge 7 项真可玩硬门 + `project60` G2 根治 + HTTP/1.1 SSE 死锁解除与 `/live-status` 550 倍提速 + L1 全套升级；已于 2026-12-25 达成 Godot 4.7.2 全链路真 API `RELEASED`）。任何 AI 或成员接手本仓库，先读本文件，再读 `herme/` 与相关 `docs/`。
> 本文件只写已实证的现状；状态变化后请随提交一起更新本文件对应段落。

## 1. 项目是什么

多智能体游戏生成系统（软件工程实践第四组）：输入一个游戏想法，经讨论、编排、执行三层，
自动产出一个**人能直接上手游玩**的游戏。HTML / Godot 只是载体；机制跑通、测试全绿、
门禁放行都不算完成——人打开能玩、有反馈、知道怎么赢怎么输、能走到结局，才算完成。

已实证的里程碑：

- **HTML 版已真跑 RELEASED**（2026-12-21，`new-SE@8814cdf`，tag `release/v1.0.0`）：6/6 组真 API 合流，真实 Edge 浏览器点击 `playing→won` 验收通过，成品已归档 `release/html5/2026-12-21_xiyou-nverguo_v1.0.0_8814cdf/`。
- **Godot 4 全链路（含 `v3 + XINTEG-STATIC-01` 接缝硬门）已真跑 RELEASED**（2026-12-25，`new-SE@1ff7725`，tag `release/v1.0.0`）：L1 冻结 handoff → L2 纯 LLM 建图（9 组，`pilot=True`）→ L3 全部 9/9 组真 API 合流 → `XINTEG-STATIC-01` 3 项接缝硬门 `REAL PASS` → `QA-FINAL` 与本机 Godot 4.7.2 无头真实入口 `playing→won` 通过 → `RELEASED`（见第 3 节），完整 125 文件成品已归档 `release/godot/2026-12-25_one-click-door-godot_v1.0.0_1ff7725/`（待成员本机 GUI 打开目视试玩复验）。

## 2. 三层架构与分工

共享底座 `se_contracts/`（契约、模式、场景回放、发布计划）+ `se_llm/`（模型调用），
三层零跨层导入，只经契约与协议通信。

- **L1 讨论层**（`deliberation/`，入口 `deliberation_app.py`）：决定 What。
产出 GDD、叙事/美术/音频/程序四张纯需求表、canon、ADR，Step 5 冻结 handoff 交付包。
零引擎/How 污染，符号（`ST_*/EVT_*/IN_*`）全闭合。契约见
`docs/layer1_to_orchestrator_contract.md` 与 `docs/deliberation_layer_spec.md`。
- **L2 编排层**（`orchestrator/`，入口 `app.py`）：把需求翻译成模块 DAG 与任务组，
按组发 **E1 授权**（E1 是开工令，不是任务表；任务表/handoff 预载），
负责调度、审计与独立复验（L1 确定性检查 + L2 独立 QA）。**L2 不生产游戏内容**，
内部生产 Worker 已删除，执行层是必经生产路径。规范见 `docs/orchestrator_layer_spec.md`。
- **L3 执行层**（`execution_plane/`，入口 `execution_app.py`）：11 个角色
（程序/叙事/美术/音频四工种生产 + 对应审校 + 分派 + 总合流 QA 等）。
小包经**总合流器**（`execution_plane/total_merger.py`）增量合入执行层自有总工程，
QA-FINAL 在总工程跑，只把审计回执交回 L2。L2↔L3 走 `exec-protocol/v2`
（HMAC-SHA256 + 内容寻址 ArtifactBlobStore，spool 共享目录或 HTTP 桥）。

### 2.1 编排器（L2）内置 Agent 与确定性子系统

- 2026-12-23 L2 编排层两轮 BUG 审计修复（20 个 `orchestrator/` 模块，已整合至 `origin/new-SE@2a20609`，详见第 3 节）：
  - `engine.py`：接缝场景锁外异步编写与 `qa_registry.get_qa_spec()` 配置读取；`acceptance_contract` / `seam_acceptance_contract` 双键持久化统一；G2 场景重冻结安全清理（保留远端 `restore_seams` / `ERR_ACCEPTANCE_CONTRACT_DRIFT` 恢复与 `validate_published_plan()` 可重放契约）；E12 `seam_receipts` 延后至 `_sync_l3_integration_qa_state` 刷新权威 `head_tree` 后审计；`MILESTONE_ACTIVE` / `REWORK_REQUESTED` 状态防迟到交付回退；投影自愈与返工/撤回/复核挂起字段清理；G1 切引擎刷新写域并清理未派发旧 `e1_e8_state.json`；`decide_project_ccr` 服务端计算 `b3_exit_gate_passed`；`control("step")` 校验 `integration_owner`；`force_new_project` 重置通道游标；`get_execution_overview` 透出 `seam_receipts` / `seam_diagnoses`。
  - `acceptance_governor.py` / `acceptance_migration.py` / `fault_localizer.py` / `delta_reconciler.py`：终态 CCR 禁复判、`new_threshold` 经自动包络复核、`EQUIVALENT_MEASUREMENT` 计入 `adjustment_count`、同 scope 待决 CCR 保留锁与 `b3_owner_signoff` 回退；`v2→v3` 按真实 `task_acceptance["tasks"]` 与 `acceptance_contract["tasks"]` 做结构 diff 并补全 seam 字段；符号归属优先 `owner_req`、路径归属取最长前缀、混合未归因记录不判 `HIGH`；依赖闭包标脏纳入 `INTEG-RUNTIME` / `solo_only_blocked` 并前置校验引擎。
  - `architecture_planner.py` / `architect_registry.py` / `architecture_backfill.py` / `pilot_profile.py` / `verifier/qa_client.py`：`mode="cli"` 端到端贯通、`link_id`/`XINTEG` 去重、`force_mock` 优先初始化与组合注册表路由一致、回填跳过重插 `XINTEG-*`、不动点闭包 3 元解包、QA 配置边界钳制及 `mode_error` 无异常快照。
  - `dag_builder.py` / `cpm.py` / `descoping.py` / `topology.py` / `job_runner.py` / `state_store.py` / `e1_planner.py` / `e8_receiver.py` / `execution_channel.py` / `server.py`：保留 `INTEG-RUNTIME` 写域、0 工期拓扑排队、AUTO 回滚同步 `work["tiers"]` 与 HUMAN 阶段模拟、拓扑空值/子模块隔离/豁免口径、作业终态兜底、状态重置与事件锁读、组 DAG 校验与非规范产物路径拒绝、spool 原子序号与 cursor 重置、SSE 断连去重与请求参数校验。

- 2026-12-23 入口组先触发可选 XINTEG-STATIC-PREVIEW，未合流符号记 pending。全组 XINTEG-STATIC-01 仍为发布必需，E1 读取失败暂停激活。

- 2026-12-23 Godot 全链脚本启用 v3 与可执行 XINTEG，进波前检查冻结接缝。两处独立 QA 使用 glm-5.4，传输失败可降级 kimi-k2.7-code，流式、16384 tokens、超时截至 180 秒。QA 先归一响应，纠正时附原上下文及上轮回答前 4000 字，空内容或 length 按传输失败处理。GLM 建图请求低推理量，解析失败回喂摘录修复。

- 2026-12-23 L2 QA 在 mock 与模型路径均保留完整 contract strength 审计 JSON，避免按字符截断 advisory_findings。判卷口径不变。
- 2026-12-23 真跑 seam-verify3：接缝契约真生成（XINTEG-STATIC-01，8 组触发，basis 三字段齐），L2 QA 格式纠正 0 次（上轮 221）；场景著写补 reasoning_effort/max_tokens、恒真场景剔除、校验失败切 fallback 模型；生产者文件字段别名归一。未 RELEASED：SYS-002 卡 SYS.L1.v1 返工 26 次挂起，仅 TECH/M06 激活，seam receipts 仍 0、INTEG 未启动；SYS 任务 repair_round escalated 有记录（R-03 局部证据）。全量门禁 122/126，清理运行时插件状态后 2 模块转绿，有效 124/126，余 2 环境红。

- 2026-12-23 formal 补齐 G2 接缝恢复。优先沿用冻结依据，缺字段时从已编译契约恢复或按接缝治理配置重编译，已有接缝摘要不匹配则阻断。已冻结场景不能跳过缺字段修复，无接缝项目不注入。L2 审阅按 AC 标注确定性实测 PASS，已有结构化判卷的 AC 跳过 SYS 历史反驳。
- 20261222 优化包本地验证：独立 QA 摘录预算关键文件（契约必备/运行时入口/声明测试/AC 点名，与 contract_grounding key_paths 同口径）按单文件硬上限（契约 24K、验收绑定按既有上限放大至 48K）优先全量摘录，剩余总预算（90K/验收绑定 150K，不变）水位均分非关键文件；关键文件超硬上限或总预算耗尽仍标 truncated 并按未证实拒绝，key_file_excerpt_status 与实际摘录同源（附 excerpt_chars/excerpt_limit）。此前按文件数均分使 game/src/main.gd（9166–9354 字节）被截断、INTEG 两波被拒（opt_wave7-15）。格式纠正仅传问题、缺失 AC 和已覆盖摘要，最多两轮，耗尽按 NO_VERDICT 处理。调用配置 max_tokens 默认 24576、上限 32768。L2 与共享接入校验仅对签批且纳入 handoff 哈希的 Step 4 符号豁免核对全量实际缺口，L2 warnings 记录符号和签批人。其他拦截器与 HARD 不变。

> **维护要求**：每次修改编排器架构、Agent 角色/提示词/路由、门禁与验收策略、L2↔L3 协议或拓扑可视化并验证通过后，**必须同步更新本节与第 3 节现状**。

L2 编排层零生产型 Worker（`orchestrator_produces_game_artifacts: false`），当前仅内置 **2 个独立 LLM Agent 角色**（在 Studio「动态模型中心」独立槽位托管、可零重启热切换，严禁与 L3 生产模型混用），其余调度、建图、CPM、Git 沙箱与 L1 机械检查均为确定性 0-Token 引擎：

1. **DAG 架构师（`ROLE_DAG_ARCHITECT` / 槽位 `orch::ROLE_DAG_ARCHITECT`）**
   - **模块**：`orchestrator/architecture_planner.py`、`architecture_compiler.py`、`architect_registry.py`、`architecture_backfill.py`、`pilot_profile.py`
   - **配置与接口**：`orchestrator_runtime.yaml` → `dag_architect`（持久化 `_architect_settings.json`）；`GET/POST /api/settings/architect-model` 与 `/test`；支持 HTTP API 与本地 CLI（`CliArchitectClient`）。
   - **职责与护栏**：将第一层冻结 `HandoffBundle` 拆解为模块化架构方案（`modules` × 微步骤 × `cross_links` / `arbitration` × `XINTEG` 联调检查点 × `risks` 风险与缓解措施 × 可选 R-02 `pilot_profile`）。不合规输出自动修复（默认 2 轮）；**默认 `fallback: error` 禁止静默降级为确定性建图**——失败先经模型池探活切模重试，仍失败显式抛 `ERR_ARCH_PLAN_FAILED` 停机，仅显式 opt-in 的 `deterministic` 模式用于测试/离线；旧版 `_architect_settings.json` 的 `fallback: deterministic` 不得覆写运行配置（`architecture_plan.json.meta.fallback_reason` 只作诊断）。`POST /api/projects/<id>/architecture/plan {"force": true}` 在尚未批准 G2 场景且未派发 E1 时可真实重调架构师并刷新任务图；已锁定后返回 `can_replan: false` 与原因。提示词强制按**垂直可玩切片**打包（同一玩法闭环的 `SYS+ART+AUD+NAR` 同组），禁止按纯工种横切成孤岛；旧项目回填视图严格标 `backfill: true, executable: false`（只读诊断）；R-02 垂直切片扩面闸门由 `pilot_gate: auto` 强制执行，LLM 不可自行关闭。
2. **独立 QA 与验收场景审阅员（`ROLE_QA_INTEG` / 槽位 `orch::ROLE_QA_INTEG`）**
   - **模块**：`orchestrator/verifier/qa_client.py`、`level2_qa.py`（下沉至 `se_contracts/level2_qa.py`）、`scenario_runner.py`（下沉至 `se_contracts/scenario_runner.py`）
   - **配置与接口**：`orchestrator_runtime.yaml` → `qa_verifier`（持久化 `_qa_settings.json`）；`GET/POST /api/settings/qa-model` 与 `/test`；支持多模态 `vision: true` 与 `fallback_model` 降级（硬上限 `timeout_sec <= 180s`、`max_attempts <= 4`）。
   - **职责与护栏**：贯彻「作者不验自己」双盲独立——（a）锁外异步编写只读 `scenario/v1` 验收场景（L2-2）；（b）基于完整清单、真实文件摘录、视觉图与契约证据独立评审（L2-4），判 `REQUIREMENT_DEFECT` 强制逐字引用原需求触发 G3 变更单，避免甩锅死循环；支持 R-04 绑定提示词/规则/上下文/运行时版本的缓存复用与溯源审计；SYS 契约口径（mode 时长分支/约定推进量/warn 数值接地/冻结场景 se_drive 覆盖）除提示词 `SYS_QA_GUIDANCE` 外另有程序化复核 `_refute_sys_contract_claim` 剔除与明文约定矛盾的误杀 clause（须产物 transitions 事实确证，具体行为错误保留 FAIL）；audit_backfill 复验只重试结构化机器类（NO_VERDICT/传输）失败，语义 REJECTED 不重试。
3. **编排器 0-Token 确定性核心子系统**
   - **接入安检**：`handoff_loader.py`、`contract_validator.py`（规范化 SHA-256、兼容 v1.0~v1.2、物理隔离 `ideas_backlog.md`）。
   - **建图排期与减重**：`dag_builder.py`（Kahn 判环）、`estimator.py`、`cpm.py`（关键路径与 4 级优先级）、`tech_bootstrap.py`（`ST_*/EVT_*/IN_*` 契约与独占写域）、`descoping.py`（`Q3→Q0` 减重与核心保护）。
   - **调度/收敛/升版**：`engine.py`、`project_fsm.py`（7 态与 G1~G4 门禁）、`job_runner.py`、`budget_guard.py`、`context_packer.py`（L2-5 契约 ID 白名单与内部符号分离）、`delta_reconciler.py`（L2-6 返工上限/停滞检测/`QA_FAILED` 终态/Delta RFC 精确复用）、`change_request.py`。
   - **沙箱 Git / L1 校验 / 协议桥 / 可视化**：`git_sandbox.py`、`workspace_manager.py`、`harness_bootstrap.py`、`verifier/level1.py`、`check_registry.py`（`EXTENDED_CHECKS` 登记 4 项 `SEAM.*` 接缝检查与 2 项数值探针 `AUD.DUCKING.LATENCY_MS`/`PERF.FRAME_RATE.FPS`，不动 27 项 YAML 计数）、`deliverable_audit.py`、`e1_planner.py`、`e8_receiver.py`、`delegation_contract.py`、`execution_channel.py`、`integration_contract.py`、`topology.py`（只读拓扑、`arch.risks` 格式化与 `xintegr` 节点接缝回执/诊断投影）、`server.py`（含独立架构画布 `/architecture.html`、`/architecture/`，以及唯一 CCR/接缝观测接口：`GET /acceptance-contract`、`GET /seam-receipts`、`POST /change-requests/v2`、`GET /execution/criteria-change-requests` 及 `adjudicate`/`reject`/`withdraw`/`review` 四条动作路由）。
   - **L2 接缝治理与故障归因（已于 2026-12-24 收口：保留接缝与归因核心，删除重复 Stage B `acceptance_governor`/`acceptance_migration` 与 `/ccrs`/`/migrate-v3`/`/revoke` 平行路由）**：
     - 保留共享底座 `se_contracts/seam_governance.py`（已裁去 Stage B1 死 CCR DTO/追踪器，聚焦冻结 `SeamVerifyReceipt`、`SeamReceiptStatus` 状态机、6 错误码、`[TARGET range=MIN~MAX target<=V]`/`target>=V` 解析器与 `seam_scenario/v1`）及 `se_contracts/seam_runner.py`（`seam_runner_code_digest()`、`SEAM.CONTRACT.SYMBOL_CLOSURE`、`SEAM.BUILD_AND_ENTRY_STATIC`、`SEAM.ASSET.INDEX_BINDING`、`SEAM.REPLAY.CROSS_MODULE`、双模取树与 L2 本地强制复跑 `HARD` 回放接缝）。
     - 保留 L2 编排器模块：`orchestrator/acceptance_compiler.py`（编译 `seam_clauses`/`seam_checkpoints`、R5-4 入口触发组硬校验、绑定资产交付物时自动发出 `SEAM.ASSET.INDEX_BINDING`）、`orchestrator/fault_localizer.py`（`fault_diagnosis/v1` 四级置信度 `INFRA`/`HIGH`/`MEDIUM`/`LOW`，保留 `solo_passed_tasks` 不替集成免责，`auto_reopen_high_confidence_only` 默认 `false`）、`orchestrator/change_request.py`（`change_request/v2` 与 `proven_capabilities` 三级分类）、`orchestrator/delta_reconciler.py`（依赖闭包含受影响 `XINTEG-*`/`QA-FINAL` 标脏，严格排除 `solo_only` 复用）；唯一单任务验收契约与 CCR 审批/撤回/等价复核/迁移链统一走 `se_contracts/acceptance_contract.py` + `contract_checks.py` + `/execution/criteria-change-requests*`；`engine._build_criteria_fidelity_summary` 直接汇总权威 `criteria_change_requests` 台账。
     - L3 与前端配套：`execution_plane/total_store.py` 独立台账表 `total_seam_receipts`（6 元幂等主键含 `runner_env_digest`，不污染 `TotalPackageStatus`）；`execution_plane/total_merger.py` 两阶段 `promotion_pending` 提交 + `reconcile()` 崩溃恢复 + `_completion_blockers()` 阻断 `declare_complete`/`run_qa_final` + `FinalDelivery.tree_archive_ref`；`execution_plane/service.py` 写事务前附带 `seam_receipts`；`frontend/architecture.js` 在 `XINTEG` 抽屉展示真实接缝回执、归因诊断与导出 `change_request/v2` 按钮；`frontend/app.js` 已删除死 `migrateBasisV2ToV3` / Shadow-Mode 退出闸门展示，仅保留单一权威 CCR 面板。

### 2.2 功能范围定版（收敛期冻结清单，2026-12-24）

在 `new-SE` 开启 `XINTEG-STATIC-01` 接缝硬门并稳定完成全链路真 API `RELEASED` 之前，**功能集合锁死如下，禁止再叠加新框架**：

- **保留并打磨的核心能力（正式交付面）**：
  1. **L1 讨论层（`Napori232`）**：Step0–Step5 流程、白板设计图、人类实时发言区「我想说」、符号闭合与验收意图标记（`[HARD]`/`[TARGET range=...]`/`[ADVISORY]`）、冻结 `HandoffBundle` 与 Delta RFC。
  2. **L2 编排层（`osjkasi`）**：LLM 架构 DAG 拆解（`dag_architect`）、确定性 Kahn 建图/CPM 排期、R-02 垂直切片闸门、E12 减重、E1 授权派单、E8 回执对账与独立双盲 QA、**单一**验收契约（`acceptance-basis/v3` + `acceptance_contract.py` + `contract_checks.py`）与唯一 CCR 入口（`/execution/criteria-change-requests/*`）、跨模块 `XINTEG` 接缝核验（`acceptance_compiler.py` + `seam_runner.py` + `fault_localizer.py`）、独立全屏架构画布（`/architecture/`）。
  3. **L3 执行层（`bornshine`）**：11 角色生产/审校/修复收敛、跨家族模型熔断与降级、总合流器（`TotalMerger`）与 `total_seam_receipts` 台账、HTML5 / Godot 4 双引擎插件与真实入口硬门（`html_release_entry.py` / `godot_release_entry.py`）、`tools/run_fullchain_godot.py`（含 `--stop-after-groups` 与 `--max-stale-waves` Canary 模式）。
  4. **统一工作台与归档**：Studio 门户（`studio/`、`studio_frontend/`）、L3 实时大屏（`/screen/`）、`release/` 真 API 成品归档、`docs/reports/` 报告归档、`herme/` 速览文档。
- **已删除（禁止死灰复燃）**：
  - `orchestrator/acceptance_governor.py`（Shadow-Mode 平行包络治理）、`orchestrator/acceptance_migration.py`（平行 `v2→v3` diff 迁移器）、`se_contracts/seam_governance.py` 中 Stage B1 死 CCR DTO/追踪器、`tests/test_stage_b_ccr_governor.py`；
  - 全部 5 条平行 HTTP 路由：`GET/POST /ccrs`、`POST /ccrs/<id>/decision`、`POST /acceptance-contract/changes/<id>/revoke`、`POST /acceptance-contract/migrate-v3`（已加 404 防回归断言锁死）；
  - `orchestrator_runtime.yaml` 中休眠 `ccr_enabled` / `l3_substantive_failures_before_ccr` / `envelope_policy` 块及 `frontend/app.js` 死 `migrateBasisV2ToV3` 按钮与 B3 退出闸门展示。
- **延后（全链真 API `RELEASED` 之前禁止立项）**：
  - 自动包络调标 / Shadow Mode B3 退出闸门（统一等人工 CCR 全链稳定后再议）；
  - 证据预算自动分片续读、Studio 启动异步化、额外可视化皮肤或新 L1 玩法视图；
  - 任何试图把 JSON `transitions` DSL 扩张成图灵完备脚本的新规则。

**整条链共同负责，不分层甩锅**：哪层出问题就地修哪层，计划、验收、发布一起复验。

- **共享规则运行时与判卷归属（2026-12-22，已整合远端 665a5a5，待真实 API 真跑）**：`se_contracts/templates/rule_runtime.mjs`（`createRuntime/init/step/stepFrame`，`when_state` 全算子 `eq/ne/lt/lte/gt/gte/in`、增量/clamp、`frame_policy`、save/load、`eval_mode` 缺省 sequential / `staged` 两阶段）为回放与 INTEG 共用唯一实现，Godot 对应 `game/tools/rule_runtime.gd`；`execution_plane/integ_runtime.py` 静态门检查规则求值代码的 import/preload，单独提及文件名不算装配；`acceptance_contract.py` 匹配器可注册（`register_check_matcher/list_check_matchers`，内置规则按优先序注册）且条款带 `verdict_owner`（deterministic/qa_rubric），`contract_checks.py` 仅 deterministic 归属允许确定性覆盖并记 `deterministic_overrides`；L2 QA 提示词对确定性实测 PASS 条款加 `deterministic_verified/qa_marker` 标注，`_refute_sys_contract_claim` 收窄为仅无结构化 verdict 历史兜底。

本地评审中的新 G2 批次使用 `acceptance-basis/v3`，冻结逐任务验收项、原文溯源、
检查配置、场景文件与调标包络。E1/E8 按授权核对计划和验收摘要；L2 对 L3 快照执行
计划与返工代次对账，正式返工重派须匹配撤回回执。CCR 可提交、查询和驳回；明确启用
的任务工种内，0-Token 包络只自动批准可证明的 TARGET 数值微调。升版保留原 G2
场景和批准，受影响组签发新 E1，已合流候选保留原授权并在新依据下独立重验。

核心契约（改代码前先理解，细节见 `docs/12_20_l2_l3_audit_remediation.md`、
`docs/l3_release_hard_gate.md`；下一阶段验收契约分层见
`docs/12_20_l1_l2_l3_acceptance_contract.md`）：

- **单一事实源**：计划、场景、产物身份、完成定义只有一个依据；
`acceptance_basis`（v2）绑定逐任务 AC、检查注册表与阈值、批准场景、组规则、
会话/交接摘要，L3 发布门与最终报告都校验它。
- **expected_groups 强一致**：正式完成要求 L2 权威计划 + 必需组全量合流；
空清单、子集、无计划清单不能缩小正式范围。
- **场景审批**：正式项目首次派发先准备场景并返回 `scenario_approval_required`，
经 G2 `approve_scenarios`（带 `manifest_sha256` 与 actor）批准后冻结；
批准场景文件贯穿合流、复验、restore，摘要漂移显式阻断。派发后改需求/验收
须走新规格版本、重新批准、重新验收。
- **完成权威回写**：L2 只接受匹配当前验收依据、Git 树、返工代次的 L3 报告；
L3 RELEASED 后 L2 投影为 RELEASED，返工撤回旧投影。
- **reject 回执契约**：打回后重投新包、新候选提交、新回执，旧记录留档可查。
- **发布硬门**：证据齐备才打 tag，绝不先 tag。逐组独立回执、最终 Git 树、
**真实入口验收**（HTML 用真实浏览器点击观察 `playing → won`；
Godot 用本机引擎无头导入 + 运行主场景 + 终局断言）全部通过才 RELEASED。
**mock 证据不得发布**；验收与发布必须用真实 API 证据。
- **人工关口默认开**：`approve_pending` 默认停待人工审批；自动审批须显式开启，
审计记 `auto_approver`，不得冒充人工。

## 3. 当前状态（2026-12-29）

- **长会话交接沉淀与 2026-12-29 最新未提交批次（基线 `new-SE@725af4d`；以下均经源码/接口/测试复核，不以长会话自述为准）**：
  - **长会话退役**：Orca/Antigravity Gemini 会话 `1af3fbd5-9341-483f-af07-0986187514be`（标题 `Continue Orca session work`，工作区 `D:/software-engineering`，2,600+ 步 / 53MB，续接 2,708 步的 `59244b3a-df16-4082-bf24-f946526087ac`）已过长并出现凭记忆写错接口/方法名、事实漂移；**不再续用**，后续新开会话以本文件与 `docs/12_28_live_playtest_backlog.md` 为准（纪律见 §4.8.4）。
  - **三层项目对齐**：`studio/server.py` 的 `/api/studio/status` 合并 `L1∪L2∪L3` 项目清单与计数，输出 `in_l1/in_l2/in_l3` 与统一 `unified_progress_pct/label`（进入 L3 按已合流组/总组数优先，否则按任务或 L2 CPM）；Studio 顶栏成为唯一项目切换入口，嵌入模式隐藏子层重复 `<select>` 及 L2 重复启停按钮；`01/02/03` 徽章严格绑定当前 `activeProjectId`；切到未进入 L2 或 L1 无档案项目时清空旧画布/KPI/详情并显示空态引导；L2 已派发项目显示「前往 03 执行产出」而非失效的重新建图；新增 `tests/test_studio_project_alignment.py`（3 项）。
  - **DAG 真重规划与 L2→L3 闭环**：`orchestrator/_engine_architecture.py`（`force=true` 重规划/锁定/`can_replan`）、`architect_registry.py`（旧存档不得回灌 `deterministic`）、`architecture_planner.py`（垂直切片提示词）、`orchestrator_runtime.yaml`（`human_spot_check: []`，取消 L2 对 L3 已人工审核项的二次抽检）、`orchestrator/engine.py`（`control("step")` 先同步 E8 并自动 `receive_e8_package` 审计激活已合流委托里程碑、释放预算解锁下一波）、`frontend/app.js`（L2「开始制作」真实触发 L3 `POST /execution/autorun_wave`（下划线）并支持连续自动制作、`settled.errors` 红色弹窗可见）、`studio_frontend/app.js`（持续制作按钮 + 同步解锁下一波）。新增 `tests/test_dag_replan_and_pool_isolation.py`（7 项）。
  - **INTEG-RUNTIME 返工与模型调用护栏**：`execution_plane/integ_runtime.py` 在提示词明文写入 `rule_runtime.mjs` 真实 API 契约（`canonInput(str)` 只收字符串、返回字段 `emitted`、时间推进用 `tick()/stepFrame()`）并将只读运行时源码纳入参考；`execution_plane/_service_produce.py` 返工时把上一版被拒文件原文叠加进 `integ_reference` 并启用增量修补模式（AI 只回需改文件，其余未改动写域文件自动继承，支持 `delete_paths`）；`execution_plane/ai.py` 新增 `DEFAULT_REASONING_GUARD_CHARS=36000`（`content=0` 超阈值提前中止，`SE_EXEC_AI_REASONING_GUARD_CHARS=0` 可关）、`finish_reason=length` 立即失败以便切模、推理失控/纯推理超时最多重试 1 次；`se_contracts/context.py` 将无 `req_id` 的 L2 合成任务告警降为 debug。新增 `tests/test_integ_rework_and_reasoning_guard.py`（7 项）。
  - **测试模型池隔离**：`tools/test_gate.py` 与 `tests/test_l1_l2_provider_resilience.py` 为测试子进程强制临时 `SE_MODEL_POOL_PATH`，单测不得写脏本机 `%LOCALAPPDATA%\se-game-studio\model_pool.json`；实查本机模型池 204 条、`reached_client_call` 污染 0 条。
  - **验证与实时状态（本次规范沉淀实测）**：`test_dag_replan_and_pool_isolation` + `test_integ_rework_and_reasoning_guard` + `test_studio_project_alignment` + `test_l1_l2_provider_resilience` 共 **33/33 OK（26.9s）**；4 套前端 JS 测试全绿（含 `test_arch_viz_frontend` 641 checks）。`:8080` Studio / `:8081` L3 在运行；`proj-df2bf6` 实测 **6/6 组、17/17 任务合流**、`unified_progress_label="已完成 6/6 组 (100%)"`，但 `l3_state=COLLECTING`、`integration.qa_final=null`，**尚未 QA-FINAL/RELEASED**；`proj-fd4776` 仅 L1 已冻结未进 L2。未复跑全量 L0（上一基线 175/175，2026-12-28）。
  - **台账与在研**：`docs/12_28_live_playtest_backlog.md` 是本轮实测问题总台账（完成项已勾选、随修复更新）。仍未完成：最小人类交付单元收口为「完整可玩切片」+ 首个切片自带增量运行时入口 + 音画同帧探针（`|Δt|≤50ms`）+ 切片定向修改 UI、生图模型接入（暂缓）、`TECH-001`/`INTEG-RUNTIME` 编译契约补齐（`NO_COMPILED_CONTRACT_RAW_L1_FALLBACK` 尚存）。
  - **L1→L2 `ERR_DAG_CYCLE` 误报修复（2026-12-29，本地验证通过）**：根因是历史 L1 骨架把多个系统共用同一 `gdd_id`，`gdd_index.modules` 出现重复 `GDD-M01`，L2 `build_task_graph` 生成重复 `INTEG-GDD-M01` 任务节点被 Kahn 校验误报为环路。已修：`deliberation/step2_skeleton.py` 骨架归一为 `sys_id`/`gdd_id` 补齐去重，`step3_tree_fill.py` 对历史重复 `gdd_id` 合并模块条目，`step4_auditor.py` 新增 `DUPLICATE_GDD_ID` BLOCKING；`orchestrator/dag_builder.py`、`execution_plane/server.py`、`execution_plane/integ_runtime.py`、`se_contracts/integ_runtime_contract.py` 对历史冻结 handoff 按 `gdd_id` 去重；`se_contracts/dag.py` 与 `orchestrator/dag_builder.py` 的 Kahn 校验明确区分重复任务 ID 与真环路。隔离实测：`handoff/proj-fd4776/v1.0.0`（含两份 `GDD-M01`）L2 建图 28 任务/74 边、唯一 `INTEG-GDD-M01`，L3 本地会话同形；Studio `POST /api/studio/handoff-to-orchestrator`（mock 隔离）自动启动路径返回 200、`l3_loaded=true`、`auto_started=true`；相关既有回归 66+91 项全绿，live `:8080/:8081` 已重启加载修复（未新增/保留测试文件）。

- **模型池配置改为机器本地持久化（2026-12-29）**：模型池 JSON 默认存放在各用户本机目录（Windows `%LOCALAPPDATA%\se-game-studio\model_pool.json`；Linux/macOS `~/.config/se-game-studio/model_pool.json`），支持 `SE_MODEL_POOL_PATH` 环境变量或 `model_pool.settings_path/path` 配置覆盖；首次启动自动迁移旧 `.deliberation/_model_pool.json`。已有本地配置时，启动与打开模型中心不再自动重扫/重探（仅显式「刷新扫描」「测通当前列表」触发）；`/api/studio/model-pool` 默认读取本地存档。L2 架构师/场景作者与 L3 auto-failover 统一走共享查找函数（本地路径优先、旧路径兜底）。新增 `tests/test_local_model_pool_persistence.py`（8 项），相关后端 213 项 + 4 套前端 JS 测试全绿。

- **全链路鲁棒性大修 + 深审 P0/P1 清零（2026-12-28，基于 `new-SE@6240641`）**：
  - **模型调用层彻底去 Magpie 硬编码**：L1/L2/L3 共享调用层的 reasoning_effort/流式/max_tokens/思考看门狗/熔断/Peer 升级不再只认 `provider == "magpie"`；跨厂商返工不再硬切不存在的 `qwen4-max`；OpenAI 兼容流式发送 `stream_options.include_usage` 并在 400 时自动剔除缓存，缺失 usage 时按文本估算 token 且不再伪造 `$0.01/次`；上游 HTTP 错误体保留首尾真实原因并进入异常/事件 details；Ollama 本地扫描免 Key/45s 冷启动探活、OpenAI `o1/o3/gpt-5` 自动改用 `max_completion_tokens`、Anthropic/Google 原生 base 识别对齐。
  - **Provider 切换与模型配置**：Studio / L1 / L2 / L3 前后端在 provider 切换时自动重置旧 Magpie 默认 `api_base/api_key_env`（用户自定义值保留）；非 Magpie 空 model 明确报配置错误，不再静默套 `gpt-4o-mini`/`auto/glm-5.4`；API Key 不再跨厂商回退 `OPENAI_API_KEY`。
  - **L2 QA 与契约闸门**：流式请求 400 可自动降级 `stream`/`stream_options` 并缓存端点能力，SSE error chunk 与 HTTP 200 `{\"error\":...}` 按可重试传输错误处理；`e8_receiver` 的 INTEG-RUNTIME 上下文通过共享 `se_contracts/integ_runtime_contract.py` 补联调 AC/需求/声明（`orchestrator` 零 `execution_plane` 导入），INTEG 包缺装配/声明不再被 L2 QA 静默放行；错误摘要改为保留尾部真实原因。
  - **L3 / 0-Token 脚手架 / Studio**：`html5-web` 与 `web-canvas-ts` 的 TECH-001 首次生成走 0-Token 确定性脚手架（与权威 `scenario_replay.mjs` 字段对齐，`game/src/modules/` 通配写域兼容任意项目），存在 previous_feedback/历史版本返工时回退带反馈的 LLM 路径；`rule_runtime.mjs` 字符串 `-`/`+` 赋值与数值增量区分、`html5_media_runtime.mjs` 音频/状态通用化、无头 Edge 试玩硬门 HUD/输入通用化、`asset_synth` 防重名覆写；Studio live 模式默认异步派发、SSE 代理正确传递 EOF/`close_connection`、`/live-status` 轻量快照补全 compact integration（含 `qa_final.passed/release_eligible/verification_mode`）与 `item_states`、多任务原子返工与 QA_FINAL 异常回滚；autorun 链正常停靠（含 `dependency_blocked`）不再误标 failed；已交付组的授权不再被静默自动续签（上游漂移必须走返工/重签）。
  - **前端**：修复 L3 11 角色 AI 阵容测通 400（剔除空可选字段）、L2 轻量 `/live-status` 恢复 files/artifact 与 integration 终态、`autorun_chain` 以 `outcome` 统计避免把拒收组算完成、Studio 202 任务轮询失败弹窗、独立访问防 404、provider 切换默认 base/env 重置与 Studio 模型中心按激活项目校正 `live_applied`。
  - **硬编码清理**：Step2 `tech HARD_CONSTRAINT` ADR 去西游文本/伪 refs 改为项目真实推导、`engine` 西游 canon 仅限 mock/fixture、`tools/export_godot_web.py` 删除个人 Linux Godot 路径改跨平台自动探测、委托交付分支不再把 `bornshinenew` 当唯一合法分支（`main/master` 仍禁）、`run_fullchain_godot.py` 模型名集中可被 env/CLI/claims 覆盖；`.team/` 与 `deliverables/` 加入 `.gitignore`。
  - **验证**：全量 `python tools/test_gate.py full --jobs 8` **175/175 模块 PASS（1685 ran / 14 skipped / 0 failures / 0 errors，339.01s）**；5 套前端 JS 测试全绿（`ui_truth_frontend`、`test_arch_viz_frontend` 641 checks、`test_workflow_dag_frontend`、`test_agent_chat_frontend`、`viz_topology_frontend`）。

- **L2 全链路真实 API Godot 4.7.2 达成 `RELEASED`（2026-12-25，基于 `origin/new-SE@1ff7725`，隔离 runtime `%TEMP%\se_fullchain_d2b40ee\run`，本机 Godot 4.7.2 无头控制台引擎，报告 `docs/reports/12_25_L2_fullchain_godot_released_report.md`，成品已归档 `release/godot/2026-12-25_one-click-door-godot_v1.0.0_1ff7725/`）**：
  - **首次在 `acceptance-basis/v3` + `XINTEG-STATIC-01` 接缝硬门 + 统一 `--model-claims` 动态跨厂商模型池下全链 `RELEASED`**：
    - L1 冻结 handoff `2a8b8865e0ac20df` → L2 纯 LLM 建图（`gemini-helium-high`, `llm_repaired`, `fallback_reason=None`, `plan a2b2cff4a1709bf9`, 9 组, `pilot=True`）→ G2 冻结场景 `88391b7e63633d7b`（`claude-sonnet-5-5-high`, 0 空步）→ **9/9 必需组全部 `MERGED / MILESTONE_ACTIVE`**（`verification_mode=real`, `upstream_mock_groups=[]`, 158 次计费调用 / `$12.0317`）；
    - **`XINTEG-STATIC-01` 接缝硬门实跑 `PASS`**（`@4431e83b6b30`）：`SEAM.CONTRACT.SYMBOL_CLOSURE`、`SEAM.BUILD_AND_ENTRY_STATIC`、`SEAM.ASSET.INDEX_BINDING` 全部 `PASS (REAL)`；
    - **`QA-FINAL` (`qa_final_report/v2`) 实跑 `PASS`**：`verification_mode=real`, `release_eligible=true`, `release_blockers=[]`, 独立 QA `glm-5.4` 审阅 204 份文件 `PASS`，本机 Godot 4.7.2 无头入口 `se_drive("finish")` 观测 `playing → won` `PASS`，产物 `res://tests/integration/runtime_integration.gd` 直跑 `rc=0`（0 failures），打标 `release/v1.0.0`（`4431e83b6b30` / `tree 228f5cec74ad`）。
  - **途中实跑定位并修复的 8 项关键缺陷（`d2b40ee..1ff7725`，未放宽任何门禁）**：
    - 空步不可满足场景拦截（`d2b40ee`）、`executable_xinteg_enabled + pilot_gate=auto` 架构 XINTEG 节点安全投影防扩面死锁（`c7f0b46`）、Windows Godot 清理 `[WinError 145]`（`4bbdcf3`）、`.godot/` 缓存剥离 + `core.longpaths=true` 与 L1 空 AC 桩接地兜底（`f6960e6`）、`--model-claims` 池内 fallback/escalation 约束（`1e19fd5`）、Godot `INTEG-RUNTIME` `ST_GAME_STATE` 派生终局跨模块声明注入与有界 getter/局部变量分析（`80ab953` + `283875d`）、**加固 `INTEG.BUILD.SMOKE` 拦截 Godot exit 0 下的 `SCRIPT ERROR / Parse Error` 及非静态 `RuleRuntime.create_runtime(...)` 调用**（`aa0fb6b`）、修复 `run_fullchain_godot.py` 将 `TG-INTEG-RUNTIME` 的 `INTEG.*` 拒收路由到 item 返工（`1ff7725`）。
  - **诚实边界与下一步**：本次在途中修 bug / 切额度多次同目录断点续跑收敛，且使用 `operator_auto_approval` / `--allow-operator-reopen`（审计已明记）；尚未做「从零一键单次无断点跑完」复验，亦待成员用本机 Godot 4.7.2 GUI 打开归档工程目视体验。后续按优先级推进：产品通用性清理（开放原生多厂商/Gemini/Anthropic/OpenAI 端点与 `ModelPoolStore` 发现）→ Batch 3/4 大文件拆分。

- **L1 Canary（2 组真 API Godot）实测 PASS（2026-12-25，基于 `origin/new-SE@aa9d363`，报告 `docs/reports/12_25_L1_canary_godot_agy_multivendor_report.md`）**：
  - **动态模型池零硬编码实证**：因 `opencode-go` 周限额 429，全程通过 `tools/export_model_claims.py` 导出的 `--model-claims` 多厂商 `agy-cli` 池（Google `gemini-helium-high/medium` + `gemini-4-carbon-medium` 与 Anthropic `claude-sonnet-5-5-high/medium/low` 跨厂商异构，生产与独立 QA 严格分离）驱动真跑。
  - **2 组目标全部激活（退出码 `0`，耗时 `18m10s`，用波 `2 / 6`）**：
    - `TG-BOOTSTRAP-TECH`（`TECH-001`）：v1 经独立 QA 打回后 v2 修复通过，Godot 4.7.2 无头导入与单测 PASS、L2 独立 QA（`claude-sonnet-5-5-high`, `mode=real`）PASS，`MERGED`（commit `3df644b69e68` / tree `2f7460a5dc3e`）并激活 `TG-BOOTSTRAP-TECH-M0`。
    - `TG-M01`（`SYS-001`）：**首版一次通过**（3 calls，0 错误），Godot 4.7.2 真实场景回放 PASS、`INTEG.BUILD.SMOKE` PASS、17 项合流核验（含全部 8 项 `V6.XINTEG.*`）PASS、L2 独立 QA（`claude-sonnet-5-5-high`, `mode=real`）PASS，`MERGED`（commit `02d68020d06e` / tree `506bab749b7e`）并激活 `TG-M01-M1`。
  - **本轮落地的关键修复链（`58a14cb`..`aa9d363`）**：
    - 批次 1+2 技术债清理（`235991a`）：`tools/export_model_claims.py` + `run_fullchain_godot.py --model-claims`；`se_contracts/_legacy_sys_rebuttal.py` 抽离；L0 全量门禁 `python tools/test_gate.py full --jobs 8` **138/138 模块 / 1,329 用例全绿（281.61s）**。
    - 混合 CLI+HTTP 模型池与 L1/L2/L3 实测问题修复（`61eb891`、`42207c9`、`379a7c5`、`ab56c54`、`ded2b40`、`67dc563`、`aa9d363`）：修复 `agy-cli` >22KB 权限死锁、L2 QA / 场景作者 `adapter="cli"` 支持、本地网关 `reasoning_effort="none"` 与重试上限、否定语境误判存档与单调状态假矛盾、CLI→API 熔断切流，以及 `architecture_planner._clean_text` 截断契约符号 `ST_DOOR_PROGRESS → ST_DOOR_PR` 导致 `TG-M01` 6 次被 `V6.XINTEG.XINTEG-CORE-BEAT.4` 误拒的 P0 bug（本轮直接复测 PASS，定向 68/68 L0 回归通过）。
  - **仍待推进**：同波第二切片 `TG-M04`（`SYS-002`）连续 2 次同错误指纹触发收敛硬闸 `WAITING_DISPOSITION`（`block_id=4c880bb1-db82-47cd-8eb9-cb05f630ba0e`），其余 7 组与 `TG-INTEG-RUNTIME` / `QA-FINAL` 尚未跑完；大文件分批拆分（Batch 3/4）与产品通用性清理待 Canary 后择机启动。

- **真实全链 realrun9 未 RELEASED（2026-12-24，隔离 runtime，本机 magpie 网关，报告 `docs/reports/12_24_L2_L3_realrun9_run_report.md`）**：
  - 真实 L1 handoff 冻结（`realrun1/l1/handoff/one-click-door-godot/v1.0.0`，`8425a9ba5b678534`）；L2 真 LLM 建图成功（`arch source llm_repaired`, 无确定性回退，`published plan 64153aa80384f1db`，16 组/56 任务）；场景经 operator auto 审批后派发，L3 真跑 24 波，仅 `TG-BOOTSTRAP-TECH` 的 TECH-001 通过并 activate（唯一成功任务），其余 14 组因挂起未激活。
  - 卡点：**SYS-001 收敛硬闸第 3 轮 `WAITING_DISPOSITION`**（block `ab944e24-…`，round 3，fp `9d21adee…`，blocked 10:00:39Z）。47 版全部 REJECT；第 47 版 `SYS.L1.v1` 13 条 failed（SC02/SC05/SC06 断言失败，SC01/03/04 PASS）。前两轮曾 `operator_auto_approver` RETRY_ORIGINAL 解挂（round 1/2），第 3 轮未再解挂。**需负责人拍板**（再授权或改契约/场景，须走 G2/TARGET 变更）。
  - 当日修复提交：L1 Step4 冻结骨架清洗与空正文重试、L2 架构师 reasoning_effort/建图确定性修复、tools 全链脚本网关模型校验与测试环境自包含。
  - 门禁：最新源码（含 17:26 三提交）全量 `python tools/test_gate.py full --jobs 8` **133/133 PASS / 1297 ran / 17 skipped / 796.63s**（`full_gate_final_1811.log`，18:11–18:24）；此前一手为 `full_gate_after_gate_timeout.log` 133/133（1294 ran）。
  - 仍未闭环：证据预算自动分片（`se_contracts/level2_qa.py:2425-2436`）、G2 重冻结 L2→L3 重派 E2E 测试。
  - **本轮真实全链遇到的问题（已记录，供负责人决策与下轮接手）**：
    1. **SYS-001 卡在收敛硬闸（阻塞发布）**：累计 47 版全部被独立 QA `REJECT`；最新版 `SYS.L1.v1` 13 条 failed（SC02/SC05/SC06 断言失败，SC01/03/04 PASS）。前两轮由 `operator_auto_approver` 以 `RETRY_ORIGINAL` 解挂，第 3 轮进入 `WAITING_DISPOSITION`（block `ab944e24-…`，fp `9d21adee…`），收敛硬闸禁止自动审批再次解挂，必须负责人按「验收标准不变再授权一轮」或「走 G2/TARGET 变更」拍板。
    2. **SYS 产物口径缺陷（机理线索，非免责）**：最新产物 `inputs` 写成 `["IN_PRESS_BUTTON","IN_CONFIRM_RESTART","IN_SE_DRIVE_ACTION","IN_PICK_GATE_WORD"]`，其中 `IN_PICK_GATE_WORD` 属 SYS-002；`eval_mode: staged` 下 `phase: post` 过渡未生效，SC02 一次 finish 后仍停在 playing。v24、v36 曾 SYS.L1 全 PASS，但被 `AI.REVIEW` 以契约未逐字复制/同帧跳变/无计时规则等理由驳回；v47 仍在返工。
    3. **L1 模型与 Step4 问题（已修）**：`qwen3.8-max` 草稿曾返回 HTTP 200 空正文（reasoning-only），现按传输失败重试并由全链脚本对 Step2 空响应最多重试 3 次；Step4 体检曾因冻结骨架/模板残留 Godot/Unity/GDScript 触发 `HOW_BLACKLIST_HIT`，现生成时下发 `FROZEN_CANONICAL_RULE` 并在自动修复前递归清洗骨架与全部交付文本。修后真 API Step4 阻断项归零（剩 2 条 WARNING）。
    4. **L2 架构师/建图问题（已修）**：本地 qwen4-max 用 `reasoning_effort=low` 时 16K tokens 全耗在推理、无正文返回（`finish_reason=length`、completion_tokens=0），导致 `E_JSON`；glm-5.4 架构建图曾 300s 超时；LLM 返回还出现 `E_MODULE_TOO_LARGE`（M01-A 含 7 任务）、漏任务、任务挂错模块和非法 `pilot_profile`。现工具映射为 `opencode-go/deepseek-v4.1-flash` + `reasoning_effort=none`，planner 增加超 6 任务确定性拆分、错模块重归位 `W_TASK_MODULE_RELOCATED`、漏任务补全 `W_COVERAGE_AUTOFILL`、pilot_profile 丢弃后确定性推导 `W_PILOT_REPAIR_DERIVED`；真跑建图成功（`llm_repaired`，16 组/56 任务）。
    5. **工具与测试环境问题（已修）**：全链脚本硬编码模型池过期（`qwen3.7-max` 等 404）；`test_total_merger` 在 Windows 上耗时约 500–605s，原 600s 模块超时导致偶发 `TIMEOUT`，`tools/test_gate.py` 默认超时已升至 900s；多个测试隐式读取 gitignored `.studio_engine_plugins.json`/模型设置，现显式传 `web-canvas-ts` 或改读受控夹具快照；`test_check_presentation` 曾指旧 12-21 归档包，现改指 12-24 新包；`test_playwindow::test_symlinks` 在无符号链接权限（WinError 1314）的 Windows 上改为 `skipTest`。
    6. **仍遗留的未闭环项**：证据预算超限只降级为可重试 `evidence_incomplete/NO_VERDICT`，自动分片/摘要续读未实现；G2 重冻结后的 L2→L3 重派缺完整端到端测试。另有低优先级代码卫生项：`deliberation/engine.py` 的 `system_interaction_matrix` 循环内存在一处无条件 `fixes_applied += 1` 缩进残留（本轮未改共享范围，留待 L1 负责人清理）。

- **L2 交互根治、三层项目统一联动与场景编写加固（2026-12-24，基于 `a7373ce`，待跨负责人复核 `se_contracts/` 与 `deliberation_frontend/`）**：
  - L2 编排前端与本地建图（`osjkasi` 范围）：`frontend/app.js`（`?v=7.0.4`）与 `frontend/index.html` 修复字典形态 `dispatch_blockers`/`scenario_authoring_errors` 展示、刷新后从 `/control-jobs` 恢复 G2 审批与运行中按钮态、`409 ERR_JOB_CONFLICT` 自动接入 `active_job_id` 轮询，以及 `waiting_pilot` 误报红框与派发提示顺序（新增 `presentDispatchResult`）；`orchestrator/architecture_planner.py` 对本地 `magpie`/`ollama`/`lmstudio` provider 不再在缺 `MAGPIE_API_KEY` 环境变量时提前报错退回 `deterministic_fallback`。
  - 三层统一项目联动与刷新保留现场（涉及 `studio_frontend/`、`frontend/`、`deliberation_frontend/`）：统一持久化 `rjgc_studio_active_project_v1`、`rjgc_studio_active_layer_v1` 与 URL `#layer=&project=`；`studio_frontend/app.js`（`?v=7.0.1`）刷新时向 iframe 注入 `?project=` 并广播 `studio:select-project`，拦截非用户触发的旧项目反向覆写；`deliberation_frontend/app.js`（`?v=7.0.1`）改为优先恢复当前项目与 `view_step`，空缓存按 `updated_at` 选最近项目（修复总回退字母序 `proj-25e762`）；`frontend/app.js` 保留 L2 视图偏好并在未送入项目时显示 `#l2-sync-notice`。
  - 计时/单输入系统场景编写加固（涉及双签共享层 `se_contracts/scenario_runner.py`，未放宽任何防假绿门禁）：`_author_scenarios_via_llm` 新增 `all_contract_inputs` 与 `coverage_requirements` 载荷，强化首轮与 `revision` 的反 `inject_event` 回显、带 `input` 状态变化与 `negative_required` 约束提示。
  - 验证范围：`py_compile` + 三前端 `node --check` + `ui_truth_frontend.test.mjs` + `test_arch_viz_frontend.mjs`（641 checks）+ 无头 DOM（87 checks）+ 定向 6 模块单测全绿（提交前新鲜复跑确认）；真实 API 实跑方面仅观察到 `proj-6cd5b6` 已过 G2 场景冻结并成功派发 `TG-BOOTSTRAP-TECH`（`TECH-001`），**尚未完成真机浏览器目视与完整 L1 Canary / L2 全链真实 API 复验**。
- **L3 整包试玩窗（2026-12-24）**：执行页可选 HTML 与 Godot Web 整包直接玩，展示版本并预留 signoff（head 为空，签核流程未做）；只发现 release/build 成品包，运行时总工程当前版未接入。已补 Godot 4.7.2 Web 导出模板并导出 BubbleDoor 到 build/godot-web（wasm 约 39.5MB，产物不入库）；本机 Chromium 经独立执行页与 Studio 代理两条路径实玩验证：HTML《西行因果录》点击推进至第 2 日、Godot 按压松手推进石门层数，试玩窗测试 7/7。实玩暴露的游戏本体问题已修（2026-12-24）：Godot 内嵌 Noto Sans CJK SC 子集字体重打包 v1.0.1_fontfix、导出脚本加 CJK 字体检查防线；HTML 美术 SVG 按场景/状态真渲染、路径清单与 ST_ 内部名移出画面、tools/check_presentation.py 表现层检查防线。遗留：Godot HUD 计数与标题重叠、HTML 差分图为抽象几何非人像。

- **阶段 1 L2 减法收口：双 CCR 平行路由与治理 UI 统一 + 自包含测试修复（2026-12-24，基于 `0353dd2`）**：
  - 删除 `orchestrator/server.py` 与 `orchestrator/engine.py` 中 4 条平行 Stage B CCR 路由与门面方法（`GET/POST /ccrs`、`POST /ccrs/<id>/decision`、`POST /acceptance-contract/changes/<id>/revoke` 及 `get_ccrs`/`submit_project_ccr`/`decide_project_ccr`/`revoke_project_contract_adjustment`），净减 109 行；
  - 统一收口至权威入口 `GET /api/projects/<id>/execution/criteria-change-requests`（附加 `fidelity_summary`、`change_log`、`acceptance_contract_revision`）与既有 `adjudicate`/`reject`/`withdraw`/`review` 4 条动作路由；`orchestrator/acceptance_governor.py` 保留为纯包络/影子评估工具库，且 `build_fidelity_summary` 改读单一权威 `criteria_change_requests` 与 `acceptance_contract.change_log`；
  - `frontend/app.js`（`?v=7.0.1`）合并两张 CCR 卡片为单一「验收标准变更请求（CCR）与包络治理」卡片，删除 `ccrsData`/`decideStageBCcr`/`submitNewStageBCcr`/`revokeContractAdjustment`，修正 `withdraw` 仅在已生效 `APPROVED` 条目显示，补齐 `review` 证据表单与 `expected_plan_sha256`/`expected_acceptance_basis_sha256`；
  - 同步修复两项 L0 既有红：`tests/test_integrated_features.py` 执行角色数断言由 `10` 更新为 `11` 并校验 `exec::total_qa`；`tests/test_model_pool.py` 改读无凭据受控快照 `fixtures/config/l1_runtime_settings_live.json` 与 `fixtures/config/l2_qa_settings_live.json`（与 `l3_roster_live.json` 同口径，满足 §4.1 自包含要求）；
  - 验证：`py_compile` + `node --check` + 秘钥扫描通过；`node tests/ui_truth_frontend.test.mjs`、`node tests/test_arch_viz_frontend.mjs`（641 checks）、无头 DOM（63 checks）通过；定向 L0 回归 9 模块 **67/67 OK（63.750s）**；修复后 4 模块 **59/59 OK（29.369s）**（含 `test_integrated_features` 4/4、`test_model_pool` 45/45、`test_stage_b_ccr_governor` 5/5、`test_ui_bridge_and_projections` 5/5）；全量门禁 `python tools/test_gate.py full --jobs 8`（修复上述两项测试前实跑）**129 模块 / 122 通过 / 7 失败**（余 5 项均为 Windows 沙箱限制，非代码回归）。
  - 未动共享双签层 `se_contracts/`、`se_llm/` 及其他负责人源码目录（`deliberation/`、`execution_plane/`、`plugins/`、`tools/`、`herme/`、`release/`）。

- **全三层与 Studio UI 升级及跨层桥接补齐（2026-12-23，本地单测/无头 DOM/Mock HTTP 探针证据，非真实 API / 非真机浏览器目视）**：
  - 范围：
    - 跨层后端桥接：`model_library.py`（补齐 `exec::total_qa` 第 11 角色路由与独立性安全降级、保留 `escalation`）、`studio/server.py`（初始化 `autorun_jobs`、扩展长超时代理后缀、支持 `change_request/v2` 回流透传、`_collect_live_applied_models` 补齐 `exec::total_qa`）、`se_contracts/integration.py` & `execution_plane/total_merger.py`（快照投影新增 `packages` / `completion_blockers` / `missing_expected_groups`）；
    - L1 讨论台：`deliberation_frontend/`（`index.html`/`styles.css`/`app.js` 补齐新增能力与体验更新）；
    - L2 编排台与架构画布：`frontend/`（`index.html`/`app.js`/`styles.css`/`architecture.html`/`architecture.js`/`architecture.css` 新增「契约与治理」面板、G2 场景审批/重审、独立 L2 模型配置、异步 `/control-jobs/step`、CR v2、`XINTEG` 进度与证据/归因抽屉、R-02 试点徽标及 SSE 实时刷新）；
    - L3 执行台与大屏：`frontend/`（`execution.js`/`screen.html`/`screen.js` 补齐 `NO_VERDICT`/`stale`/`real_entry`/`seam_receipts`/`completion_blockers`/`DIRTY` 复验清脏、`reject_total` 范围选择、`activate` 审批字段、`autorun_chain`、恢复/死信/11 角色直连 Roster 编辑器及大屏通用组名与 CLI 模式）；
    - Studio 门户：`studio_frontend/`（`index.html`/`app.js`/`styles.css` 补齐 L3 `mixed` 有效模式显示、`mode_mismatch`/`mode_notice` 提示、`exclude_expensive` 透传、L3 实时证据兜底及 CR v2 字段中继）；
    - 新增测试：`tests/test_ui_bridge_and_projections.py`（4 项）。
  - 验证结果：全部修改 JS 文件 `node --check`（含 `deliberation_frontend/app.js`）通过；`node tests/test_arch_viz_frontend.mjs` **641 checks 通过**；`node tests/ui_truth_frontend.test.mjs` 通过；无头 DOM 脚本 55 checks 通过；`py_compile` 通过；`python -m unittest tests.test_ui_bridge_and_projections tests.test_architecture_ui_and_model_roles tests.test_studio_unified tests.test_roster_defaults tests.test_model_library_and_fixes tests.test_model_circuit_breaker -v` **48/48 OK（58.763s）**；隔离临时目录三层合并 `StudioHTTPServer` 实时 HTTP 探针验证 15 静态路由 + 8 API 路由全返回 200。
  - 未完成：尚未在可见桌面浏览器做人工视觉/交互验收，亦未执行真实付费 API 全链路运行。

- **L2 编排层两轮客观审计与 BUG 修复（2026-12-23，已变基至 `origin/new-SE@2a20609`，单测/夹具证据，非真实 API）**：
  - 范围：整合 20 个 `orchestrator/` 模块修复与 `tests/test_orchestrator_bug_audit_fixes.py`（21 项），保留远端 `52191ad`（§8.1 回执重铸、§8.6 熔断、QA 格式治理）与 `2a20609`（浮点容差、建图交付项、HTTP/网关限额、接缝分层、`XINTEG` fail-closed、委托分支校验）全部改动。
  - 门禁与复验（变基至 `2a20609` 并解决冲突后新鲜实跑）：
    - `py_compile`：20 个 `orchestrator/` 修改模块与 `tests/test_orchestrator_bug_audit_fixes.py` 全部通过；
    - 定向回归（20 模块，含 `test_orchestrator_bug_audit_fixes`、`test_g2_seam_republish`、`test_new_se_execution_contract`、`test_fix412_g3`、`test_a0a_seam_governance`~`test_stage_b_ccr_governor`、`test_ccr_general_adjudication`、`test_ccr_boundary_flows`、`test_projection_recovery`、`test_v6_architecture`、`test_r02_vertical_slice`、`test_architecture_ui_and_model_roles`、`test_transport_and_gate_limits`、`test_l2_qa_format_repair`、`test_l2_l3_model_resilience`、`test_protocol_security`、`test_e12_sender`）：**190/190 OK**（270.717s）；
    - 前端断言：`node tests/ui_truth_frontend.test.mjs` 通过、`node tests/test_arch_viz_frontend.mjs` **641 checks 通过**；
    - 全量门禁 `python tools/test_gate.py full --jobs 8`：**128 模块 / 123 通过 / 5 失败**（`1263 ran / 14 skipped / 4 failures / 3 errors / 790.98s`）；`test_new_se_execution_contract`、`test_fix412_g3`、`test_orchestrator_bug_audit_fixes`、`test_model_circuit_breaker`、`test_l2_qa_format_repair`、`test_transport_and_gate_limits`、`test_mock_e2e_flow`、`test_total_merger` 均已通过；其余 5 模块均为 Windows 沙箱/环境限制：`test_engine_plugins_godot_html`（Godot CLI `Access is denied`）、`test_execution_remote`（沙箱回环端口 SYN 超时；独立探针确认 `app.py --mock` `channel=spool` 在 2.49s 返回 200 OK）、`test_l3_release_hard_gate`（Edge CDP `WebSocketTimeoutException` / `real_entry_failed: Connection timed out`）、`test_single_chain_release_e2e`（`jobs=8` 并发下 `.se-total.json` 未归因阻断）、`test_viz_topology`（2x `WinError 5` 拉起 `node` 子进程）。
  - 未完成：本轮均为本地单测/夹具证据，未执行真实付费 API 全链路收敛或 Godot 4 CLI 发布验证。

- 本轮六件已修（回放浮点、建图交付项、HTTP 与网关等待上限、接缝分层、XINTEG 读失败阻断、委托分支校验），待队友真 API 验证。延后记账：模型独立性全套、凭据 env 白名单、Studio 异步化、QA 重试放大器、RELEASED 测试覆盖、PR #23/main 角色。

- QA 格式、配置、建图与接缝修复本地验证通过，指定四模块 55 项及相邻回归 20 项。使用夹具和 HTTP 桩，尚未验证真实模型恢复率或新批次接缝回执。

- 2026-12-23 formal 原红 18 模块复跑 237 项，222 通过、1 跳过、2 失败（本地设置缺失）、12 错误（11 项套接字受限、1 项缺 Chromium）。恢复入口夹具并隔离 Web 测试选型与升级测试 roster。原失败中 4 项受套接字限制未到原断言。详见 `docs/12_23_formal_gate_repair.md`，未复跑全量或真实 API。

- **formal 本地 T1～T5 验收**。补齐 Python staged 两阶段快照、回放器配套运行时落盘、G2 接缝恢复与 L2 判卷标注。定向 G2 3/3、规则 11/11、熔断 17/17。执行契约缺省 4/5（缺目标分支，首次交付无回执），测试进程内提供 delegation.target_branch=new-SE 后 5/5。Godot 4.7.2 Linux 无头实跑 12 组回放夹具（含 3 组 staged）与插件构建/冒烟/回放通过，Godot 发布入口模块 11/11、入口契约 24/24。插件模块另有 2 项套接字受限报错、1 项无 MCP 服务跳过。未跑真实模型 API 或全链发布。

- **20261222 优化包本地回归**（单测/夹具，无真实 API 发布证据）
  - O1a/O7：Godot 脚本按组和错误码计波，同组连续两波 E8_L2_QA_MODEL_FAILED 返回 8。全链终局核对 RELEASED、real QA 资格、交付标签和同提交同树回执，缺证返回 9。dry-config 和 l1 单阶段成功不代表发布。
  - O1b：见 §2.1。已验证缺 AC、格式错误、已有否决不得反转和预算分摊，真实模型截断改善待测。摘录预算后修（opt_wave7-15 INTEG 两波因 main.gd 摘录截断被拒）：关键文件优先全量（单文件硬上限 24K/验收绑定 48K）、剩余均分非关键、总预算不变，超硬上限仍 truncated 拒绝；定向测试 `KeyFileExcerptBudgetTests` 4 项（大关键+多小、超硬上限、入口未列必备、多关键耗尽总预算），相邻 test_l2_qa_contract_gate/test_acceptance_contract_v3/test_optimization_1222 共 38 项与 test_qa_grounding/test_review_excerpt_feedback/test_l2_l3_model_resilience 共 66 项通过（本地单测，未跑真实 API）。
  - O4：两条 L3 镜像分支已传引擎，兼容构造器也按引擎取域。Godot/HTML 两种镜像的 INTEG-RUNTIME 写域摘要与 basis 一致。
  - O2：归并保留合法未声明引用，Step 4 按种类和符号计数并补系统声明。熔断后须显式签批，冻结 note 使用 [WAIVE_STEP4_SYMBOLS]（脚本对应 --allow-step4-fuse-waiver），step4_waivers.json 纳入 manifest.files。未授权、篡改、多余缺口及其他检查失败仍阻断。
  - tests/test_optimization_1222.py 10 项与相邻 91 项通过。另有 L1 HTTP 路由测试因沙箱拒绝创建套接字未验证。未跑全量、真实 API 或 Godot 发布。O3/O5/O6 未动。
  - 联调声明加载门只要求总工程真实存在的 *_system.json（2026-12-22 batch2 SYS-002 无声明文件致 INTEG 永不过）：`integ_runtime.static_violations/system_declarations_for` 新增可选 `existing_paths`（None=清单不可知、旧口径全要求 fail-closed），不存在的推导声明豁免加载但进 warnings/日志留痕；service 三处取总合流 repo 清单、total_verify 取合流树、L2 QA 取工作区∪manifest，绝不按候选包清单过滤（禁写声明、会整门误放行）；声明存在未加载仍整包拒绝。定向测试 `IntegDeclarationExistenceTests` 7 项。
  - 真实入口 finish 派发收敛（2026-12-22 batch2：main.gd 通用引擎只认 IN_BTN_PRESS/RELEASE、finish 无分支致 QA-FINAL real_entry_failed）：INTEG Godot AC/生产提示/审校新增 finish 别名硬规矩（`integ_runtime.GODOT_FINISH_RULE`，有无 SYS 都适用）——se_drive("finish") 须按声明模拟真实输入序列（press 多次达阈值再 release）经 transitions 到达 won，禁直写 se_state/ST_GAME_STATE="won"；静态门查运行时 .gd 有 finish 分支（测试内调用不算、main.gd 无全文不猜）+有声明时查直写 won，序列真达 won 仍由真实入口运行门判定。续跑脚本 QA-FINAL 打回后返工恢复：reject_total 置 release_rework_receipt 使 mutable=False、须 L2 重派新授权，波前先 recover_dispatch（sync+dispatch）再判 actionable，不再 STOP mutable=False；--restore-merged 对 QA-FINAL 打回组（本运行记账或 feedback 识别）禁 restore 缺陷旧版、走返工生产，误判 collateral 组仍可恢复。定向测试 `tests/test_finish_dispatch_rework.py` 10 项。
  - 发布门 approval 标签漂移兼容（2026-12-22 batch2 6/6 合流后 QA-FINAL 前置误报 `active_candidate_receipt_invalid[TG-BOOTSTRAP-TECH]`）：续跑换 `SE_BATCH_LABEL` 使契约 `approval_id` 漂移（旧 `...-b2-20261222` vs 新 `...-one-click-door-godot-b2`），plan/scenario/实质字段不变，5 组旧回执绑定旧标签被误拒。`ReleaseContract.binding_matches` 仅当把当前契约 approval_id 换成回执标签后重算 `contract_sha256` 与回执一致（证明除标签外逐字段相同）才放行，发布门与 audit_backfill 跳过判断共用；任一实质字段漂移、伪造/篡改 binding 仍拒绝、须走 audit_backfill 真复验重绑。续跑脚本 approval_id 改按 project 稳定派生。定向测试 `tests/test_release_binding_label_drift.py` 4 项 + 发布门集成 1 项。
- **检验规则语义修复 T1~T5（2026-12-22，已整合远端 665a5a5，待真实 API 真跑）**：
  共享规则运行时、`eval_mode: staged` 两阶段求值、real-entry/v1 精确状态与入口门静态前移、
  可注册匹配器/`verdict_owner`/`SYS.L1` 结构化 `target_files` 局部修复、G2 重发布保留
  `seam_contract`/`seam_checkpoints`/`trusted_seam_runner_digests` 与 L3 真实
  `seam_build_smoke_runner` 注入已落地。新增 `tests/test_rule_semantics_repair.py`（11 项）
  与 `tests/test_g2_seam_republish.py`（3 项）；验证为 Python/Node 夹具与本地 build/smoke 命令
  （非真实 API；本机无 Godot 4 CLI，Godot 回放运行用例仍 skipped）。合并后需以**新 runtime root**
  真跑验证：INTEG 复用共享运行时一次过入口门、`total_seam_receipts > 0` 且 `XINTEG-STATIC-01`
  真实触发、SYS 失败命中 R-03 局部修复。最终全量门禁（合并 665a5a5 后，`test_gate.py full --jobs 8`）：
  **124 模块 / 123 通过 / 1 失败**（1204 ran / 18 skipped / 1 failure / 0 errors，515.83s），
  唯一失败为未触碰的既有基线 `tests/test_new_se_execution_contract.py:138`（§8.1）。
  合并说明：远端 665a5a5 的 `tests/test_optimization_1222.py` 引用未随仓库提交的本地
  `run_state/run_fullchain_godot.py`，3 项依赖用例显式 `skipUnless`（其余 14 项正常执行）；
  `tests/test_finish_dispatch_rework.py` 的 finish 夹具补终局状态字面量以符合 real-entry/v1。
- **病根修复本地评审**（`bornshine/root-causes-1221`，基于 `7d548b2`）：
新增 v3 验收编译与溯源、签名 CCR 录入与待裁决、冻结数值接地模式、E1/E8 依据
对账、返工撤回回执与原授权绑定、证据摘录按规模与关键文件分配。正式 v3 改版仅在实际
Git 差异只含合流清单时跳过下游复验；其余变化仍按依赖标脏。默认执行权威 HTML
回归已走 G2、无归因拒绝、定向撤回及重派、CCR 越界待裁决和包络内升版、真实 Edge
入口 `playing → won`、隔离 Git 打标签和 L2 发布回写，模型使用确定性桩。
- **CCR 剩余三项边界（2026-12-21，本地提交，尚未推送）**：
  - 版本化撤回：`POST /api/projects/<id>/execution/criteria-change-requests/<rid>/withdraw`
    需显式人工 `actor`+`signature`、当前组授权与当前计划/验收依据摘要；追加
    `change_log.kind=withdrawal`（恢复原标准、前后摘要、签名）、契约与计划版本 +1，
    沿用原 G2 批准场景与组规则，受影响组 `REWORK_REQUESTED` 新 E1 重签复验；
    未签名/自动主体/错误授权/旧 basis/重复撤回拒绝，触碰硬指标/场景/范围改审批路径。
  - 等价测量复核：`POST .../criteria-change-requests/<rid>/review` 仅裁决
    `envelope_check=requires_independent_review`；记录独立复核主体/角色/证据/精确范围/
    结论并绑定计划版本与依据摘要（`independent_reviewers` 可配白名单）；批准追加
    `kind=independent_review`、契约/计划 +1 并重派复验；不改批准场景字节，硬指标/
    场景/非 EQUIVALENT_MEASUREMENT 类型拒绝并要求 G2/L1 人工审批；旧裁决/basis 拒绝。
  - CCR→Delta RFC：`L1_CHANGE` CCR 经签名通道进入后，有效重试
    `max(attempt_count, task.attempts_failed)` 达 `l1_escalation.retry_threshold`
    （默认 2，可按项目覆盖）即自动导出 `change_request.yaml`（
    `trigger_source=l1_contradiction_ccr`），原因/证据/阈值写入事件 audit 与状态，
    按任务/AC/原新标准去重只生成一次；仍 `AWAITING_DECISION` 等人工批准 L1，手动
    POST/G3 路径保留。测试：`tests/test_ccr_boundary_flows.py`（11 项）；
    `tests/test_single_chain_release_e2e.py` 在完整 HTML HTTP 链追加人工撤回、
    重派复验、真实 Edge 入口、隔离仓标签与 L2 持久化 RELEASED（模型仍为本地桩）。
- **item 53 结构性修复任务包（2026-12-21，已普通快进推送 bornshine 与 new-SE；基线 `6c071a6`）**：
  - 任务 1（`1347e05`）：G2 迁移重发布保留 v3 验收契约 change_log 全链与版本单调递增，
    追加带人工 actor/签名/审批快照的 `MIGRATION_REPUBLISH` 记录；L1 原文与旧契约条款
    不一致显式报 `ERR_ACCEPTANCE_CONTRACT_L1_DRIFT` 待人工裁决（不静默覆盖）；L3
    `_adopt_plan_migration` 识别迁移记录重放校验后采用；`validated_predecessors` 支持迁移代次。
    测试 `tests/test_migration_contract_chain.py`（3 项）。
  - 任务 2（`718a796`）：新增人工签名 CCR 通用裁决 `POST .../criteria-change-requests/<id>/adjudicate`
    与 `apply_human_adjudication_plan`（签名绑定 request_sha256、计划/验收依据摘要；自动主体/
    摘要不符/旧依据拒）；CLARIFY/TIGHTEN/RELAX_OUT_OF_ENVELOPE 及策略未启用或达上限的
    TARGET/等价测量可人工批准/驳回；HARD 放宽接口硬拒 `ERR_CRITERIA_ADJUDICATION_HARD_RELAXATION`；
    L1_CHANGE 人工不得直接批，`POST .../change-requests/<cr>/outcome` 或新 handoff 版本自动
    RESOLVED/驳回同步 REJECTED；SYS/场景类人工批准保持 `APPROVED_PENDING_SCENARIO_G2`，仅 G2
    重冻结后生效；RELAX 标记超包络人工批准与受影响组重派；L3 挂起只阻塞相关任务 claim/submit，
    deliver/receive/activate 不整组冻结且交付载荷携带 `pending_criteria_changes` 清单。
    测试 `tests/test_ccr_general_adjudication.py`（9 项）。
  - 任务 3（`e05b61b` + `0b57213`）：L2 投影问题发告警事件并带审计限次自愈（
    activation_not_projected 仅在已有 E8 TECH_ACCEPTED 与人工激活批准后补投影；
    authorization_drift/upstream_receipt_drift/baseline_drift 仅在复用既有回执校验验真、
    上游回执变更且产物未变/范围未变时自动重签或重派；同一问题最多 2 次超限升级人工）；
    L3 统一 `_item_inflight/_claim_live` 与 `_can_claim` 过期判据并自动释放崩溃残留 EXECUTING
    （2 次上限后挂起），授权过期同样在验真+产物未变边界内自动续期重签。测试
    `tests/test_projection_recovery.py`（5 项）。
  - 附带小项（`fde4b0c`）：L2 入站配 `protocol_key` 即强制验签；独立复核名单未配置禁用并告警；
    L2 独立回查 CCR 证据文件摘要/失败检查快照；L2 QA 证据预算超限降级为可重试
    `evidence_incomplete/NO_VERDICT`（不硬阻断）。测试 `tests/test_incidental_ccr_security.py`（2 项）。
  - 任务 4（`afba83a` + `9042304` + `2ac3247`）：契约从治理账本变执行事实源。
    编译（`afba83a`）为每条契约项产出可执行条款：`check_id`（注册表映射）、`thresholds`
    （TARGET range 解析为数值上下限+单位）、`measurement`/`evidence_spec` 结构化证据，
    无法编译项显式 `uncompiled` + `compile_warnings`（不再静默 qa_rubric）。
    确定性消费与判卷（`9042304`）：新增 `se_contracts/contract_checks.py`，按契约项
    `check_id`/TARGET range/场景回放回填逐项 verdict；HARD 失败必 FAIL、TARGET 按 range
    数值判定（超范围 FAIL/范围内 PASS，覆盖 QA 自述）、ADVISORY 失败仅记 advisory 不阻塞；
    L2 QA `contract_checks` 四布尔由确定性门事实覆盖 QA 自述并留痕 overrides。
    提示词/入口/隔离（`2ac3247`）：生产者验收段由 `contract_acceptance_prompt` 从契约生成，
    删除 SYS/Godot 提示词中游戏专属硬编码状态名与整段题材常量；遗留入口（e8_receiver、
    run_qa_final、revision.source_input/dispatch）补传 `published_plan`；无编译契约回退
    L1 原文时显式 `NO_COMPILED_CONTRACT_RAW_L1_FALLBACK` 告警（不增顶层键保持旧指纹兼容）；
    共享层游戏硬编码隔离为遗留题材白名单/通用契约驱动（SYS 反驳支持通用契约画像）；
    SYS 反驳兜底保留为过渡措施并输出 `sys-rebuttal-metric/v1` 可观测指标。
    测试 `tests/test_contract_execution.py`（12 项，含非西游咖啡店题材迷你契约全链判定）。
  - 任务 5（`c384c03`）：以 Python 解释器为语义基准对齐三引擎五处边界（mode 缺省、
    输入 ID 归一、save/load、frame_policy、恒真/空 transitions 拦截）；mjs 补 `canonInput`，
    Godot 模板补 mode 缺省对齐、save/load、frame_policy、恒真与空 transitions 拦截；
    Python 补空 transitions 拦截与结构拒绝不应用规则。常驻夹具
    `fixtures/replay_semantics/fixtures.json`（9 用例、五边界各含对齐前后对照）与测试
    `tests/test_replay_semantics_consistency.py`（4 项：夹具完整性、Py+mjs 全跑一致、
    Godot 模板静态断言、Godot 运行用例在无 CLI 时 skipped）。对齐说明与 Godot 发布入口
    验证强度差异见 `docs/12_21_replay_semantics_alignment.md`；发布证据新增
    `verification_strength`（HTML 真实指针点击 / Godot 无头直调 se_drive）。
  - **全量门禁（2026-12-21 最终复跑）**：113 模块 / 112 通过 / 1 失败（仍为既有
    `test_model_pool` 2 项本地设置夹具缺失）；1115 ran / 17 skipped / 2 failures / 0 errors
    （相对上一轮 111 模块 1099 ran / 16 skipped 新增 2 模块 16 项与 1 项 Godot 无 CLI 跳过，
    无新增失败或错误）；完整报告见 `docs/12_21_item53_structural_repair_report.md` 与
    `docs/12_21_item53_task4_5_report.md`。
- **L2 接缝治理、置信度归因、迁移与 Shadow-Mode 包络（A0a~Stage B2，2026-12-21，整合于 `origin/new-SE@bc5fb20` 之上；单元/夹具验证，非真实 API）**：
  - 与远端 `se_contracts/acceptance_contract.py` 零冲突并存：新增 `se_contracts/seam_governance.py`（冻结 `SeamVerifyReceipt`、6 错误码、`SeamReceiptStatus`、`[TARGET range=MIN~MAX target<=V]`/`target>=V` 解析、`seam_scenario/v1`、结构化三元指纹与 4 组缺失/自由文本负例）、`se_contracts/seam_runner.py`（含 `SEAM.CONTRACT.SYMBOL_CLOSURE`/`SEAM.BUILD_AND_ENTRY_STATIC`/`SEAM.ASSET.INDEX_BINDING`/`SEAM.REPLAY.CROSS_MODULE`、双模取树与 `HARD` 回放强制 L2 本地复跑）、`orchestrator/acceptance_compiler.py`、`orchestrator/fault_localizer.py`、`orchestrator/acceptance_migration.py`、`orchestrator/acceptance_governor.py`、`execution_plane/total_store.py` 独立台账 `total_seam_receipts` + `total_merger.py` 两阶段提交/崩溃恢复/`_completion_blockers()` 阻断、`frontend/architecture.js` XINTEG 回执/归因抽屉及 `/acceptance-contract`/`/seam-receipts`/`/change-requests/v2`/`/migrate-v3`/`/ccrs`/`/revoke` 接口。
  - **Stage B3 未开启**：`orchestrator_runtime.yaml` 默认保持 `ccr_enabled: false`、`envelope_policy.enabled: false`、`shadow_mode: true`、`allow_hard_auto_modification: false`、`allow_auto_conflict_descoping: false`、`q0_requires_human: true`，须累计真实 API 样本 `N>=50`、一致率 `>=90%`、误放宽 `0%`、零事故并经负责人书面签批后方可开启自动包络。
  - **验证结果（2026-12-21 整合后实跑，单测/夹具证据，非真实 API）**：
    - `python -m unittest tests.test_acceptance_basis tests.test_a0a_seam_governance tests.test_a0b_replay_and_cr_v2 tests.test_a1_asset_delta_and_matrix tests.test_a2_localizer_migration_ui tests.test_stage_b_ccr_governor -v`：**33/33 OK（51.64s）**；
    - 远端 item 53 / v3 契约回归（`test_acceptance_contract_v3`、`test_contract_execution`、`test_ccr_general_adjudication`、`test_ccr_boundary_flows`、`test_migration_contract_chain`、`test_projection_recovery`、`test_incidental_ccr_security`、`test_replay_semantics_consistency`、`test_qa_grounding`）：**81/81 OK**（加 `test_acceptance_basis` 9/9 OK 共 90 项）；
    - 前端断言：`node tests/ui_truth_frontend.test.mjs` 通过、`node tests/test_arch_viz_frontend.mjs` **641 checks 通过**；
    - 全量门禁 `python tools/test_gate.py full --jobs 8`：**118 模块 / 1140 ran / 16 skipped**，110 模块首次通过；发现并修复 `orchestrator/topology.py` `_build_architecture_view` 漏传 `overview` 参数（随后定向复跑 `test_r02_vertical_slice` + `test_v6_architecture` + `test_viz_topology` 46 项中全部 44 项 Python 用例通过，仅余 2 项 `node` 子进程 `WinError 5` 沙箱限制）；隔离复跑 `test_mock_e2e_flow` + `test_no_false_green` **15/15 OK**；其余失败项为 Windows 沙箱限制（`test_engine_plugins_godot_html`、`test_l3_release_hard_gate`、`test_single_chain_release_e2e`）。
  - **未完成**：证据预算自动分片/摘要续读未实现（当前仅超限降级为可重试
    `evidence_incomplete/NO_VERDICT`）；SYS/场景类人工批准后的 G2 重冻结完整 L2→L3
    重派真实链路未真跑验证（现有测试覆盖计划级 G2 重冻结登记）；本机无 Godot 4 CLI，
    Godot 回放运行一致性用例 skipped（模板/夹具/测试代码已落地），Godot 发布入口未补
    `InputEvent` 注入（以发布证据 `verification_strength` 标注强度差异）。下一步在有 Godot
    4.x 的机器补跑 `tests/test_replay_semantics_consistency.py`，再做证据预算自动分片续读
    与 G2 重冻结整链真跑。
- **主线分支 `new-SE`**；`main` 不直接动（合并须经负责人确认，PR #23 曾 dirty 待处理）。
`bornshinenew` 为 HTML RELEASED 的历史分支，不再推进。
- **`bornshinenew2` 修复轮（2026-12-21，自 new-SE@00f0303 切出，待负责人审查合并）**：
F18 真实入口契约 real-entry/v1（`se_contracts/entry_contract.py`，HTML
data-testid/data-game-state、Godot se_state/se_drive，生产者提示词强制+入口门
确定性预检，发布合同默认值 `default_html_cases()` 经审批写入）；F19+NO_VERDICT
三态（PASS/REJECT/NO_VERDICT，传输失败不判终检失败、不计返工、挂起待人工，
reject 后终检报告快照保留）；P0-2 冒烟作用域（bootstrap 空作用域不注入，红测试
转绿）；M05 量化门（asset_synth 逐项 keep-or-synth、state 结构化枚举、
`ART.STATE.STRUCT_DIFF` 结构差异预检）；SYS 数值接地最小版
（`SYS.NUMERIC.GROUNDING`，默认 warn 提示级，环境变量可升 fail）；收敛硬闸
（同错误指纹/产物哈希无变化硬停车，auto retryround 不得重开挂起）；R-03 局部
修复与美术升级档默认开启；P1-2 返工状态一等同步+自动重派；P1-4 engine.py
游戏专属硬编码改通用判据；编排域引擎缺失明确报错不默认 HTML；F9 只读接口与
autorun 锁解耦、F10 重启基线持久化、F14 预留文案区分；`orchestrator_runtime.yaml`
明文 api_key 已删改 `api_key_env: SE_ORCHESTRATOR_API_KEY`（旧 key 轮换仍须负责人
执行）。未到项见本轮提交说明。
- **Godot 全链路（真 API 168 轮 + 2026-12-21 续跑至波27）**：8 组曾全激活合流
（9 包 MERGED、head `9be2313`）并 declare_complete；QA-FINAL 审计回填 TG-M05
被 L2 QA SYS 语义误杀，续跑脚本旧版硬编码误判 TECH 双前缀 reject_total，
且显式判责被下游闭包扩至全部 8 组打回 QUEUED（state=REWORK、head 与 9 包
MERGED 未动）。已修：scoped reject 只重开命名组（下游改版合入标 DIRTY 复验）、
Godot TECH L1/audit 不再无条件要求 package.json（SSOT required_files 口径，
此前同指纹硬闸死循环）、续跑脚本按结构化 group_id 判责 + mutable 门 +
`--restore-merged` 正式 restore 恢复通道。恢复待批波次验证，未 RELEASED。
续跑实证修复：SYS 分档赋值级联阶梯预检+提示词矛盾修正、asset_synth intent 结构
几何、approval_mode=operator 运营裁决解挂通道、check config 等价 harness 命令
规范化、materialize 接受 result 列表为 files 别名（qwen4-max 键名不符）、L2 契约
摘录预算真放大。失败记账见续跑现场 run_state/failure_ledger_20261221.md（本地）。
游戏 `one-click-door-godot` 尚不能交付试玩。168 轮实证沉淀的待修复项见
`docs/12_20_repair_list_for_codex.md`（P0 挡 RELEASED 项在前）。
- **审计整改**（`docs/12_20_l2_l3_remaining_audit.md` → `docs/12_20_l2_l3_audit_remediation.md`）：
  P0（完成权威回写、acceptance_basis、expected_groups、场景单一来源、reject 回执）与
  P1（QA-FINAL 状态同步与 HTTP 422 失败语义、最终 QA 上下文绑定、默认 execution owner E2E、
  L3-11 前端 202 异步作业轮询）及 **L3-10**（429/连接错误/0内容超时/400 参数兼容重建不计入
  `billable_calls`、`served_model` 真实模型溯源、在途换模型锁 `roster_locked_inflight` 与强制审计）
  均已在代码与单测层面闭环；同时修复了 Windows `cmd.exe` 下 Godot CLI 优先级静默跳过 bug 与
  `TotalMerger.accept_total` 扩展字段读取异常。**仍未完成**：单链证明
  （`tests/test_single_chain_release_e2e.py`）模型层仍是确定性桩，机制通 ≠ 真模型能收敛；
  L3-11 异步作业跨进程重启持久化未做；真实付费 API 全链路尚未完成收敛发布。
- **L1 讨论层更新（2026-12-20，本轮提交）**：
  - 游戏速览对齐：Step 2/Step 5 展示 10 秒卖点、核心体验承诺与核心循环，提供「确认 / 有出入补充」，补充会带入下一次合稿；评审建议、堆 B 分歧、体检问题与抽屉文案人话化，UI 清理内部编号。
  - 需求与对话可读：Step 3 / Step 5 新增「具体要求（N 条）」弹层，可按程序/叙事/美术/音频及「UI / 可读性」筛选并关键词搜索，展开看完整要求与验收标准，切部门显示该工种理解与反例；讨论实况全文不截断、按步骤分段并人话化。
  - 文案补齐：Step 3 新增 **3B+ 文案填充**，在系统（玩法/代码）与美术/音频需求定稿后由叙事文案主笔产出全局角色名册与每个场景的短对白、旁白/简报、界面提示文案（按现有 narrative 需求表格式并入；即使 `needs.narrative=false` 或 `LORE_LIGHT` 也产出极短文案，不写长对话树）。
  - 验收意图输出：`acceptance_criteria` 语义改为交给 L2 翻译的验收意图，强制 `[HARD]` / `[TARGET range=min~max]` / `[ADVISORY]` 强度标记，历史无标签按 `[HARD]` 兜底；提示词、文案生成、Delta RFC、mock 与交接契约文档同步。新增 `tests/test_l1_plain_language.py`、`tests/test_l1_copywriting.py`、`tests/test_l1_acceptance_intent.py`，相关 L1 回归通过。
  - UI 精简硬性规定：`UI_SIMPLICITY_HARD_RULE` 写入 Step 2 主策起草/合稿/评审、Step 3 各工种/场景节拍/文案提示词及文案验收标准、Step 4 体验体检——玩家可见界面只留当下判断/行动必需的最小信息，同一屏只突出一个行动焦点，能用图标/形状/短词说清就不写长句，严禁堆砌装饰性文字、设定解说、重复提示、内部代号、占位词和玩家看不懂或用不上的「莫名其妙信息」；任何新增 HUD/弹层/提示/文案必须说明何时出现/看到后做什么/何时消失；前摇读条、关键判定与交互热区永不被遮挡；同一时间只教一个新操作/新概念；每个界面/场景须给信息预算（同屏元素数、文字行数/字数上限）并写成可验收标准。交接契约与 L1 规格文档同步为硬禁令。
  - 白板设计图与人类发言区（本次续更）：新增确定性 SVG 白板设计图（`deliberation/design_boards.py`：概念总览 / 首屏画面线框 / 核心循环与场景路线三张，0 Token、不走生图；会话响应返回 `design_boards`，顶栏与 Step 1/2/3/5 可打开，人类发言以批注便签画在图上）；新增持久化人类发言区「我想说」（`HumanNote` / `human_notes`，`POST /api/projects/<id>/human-notes` 与删除路由），仅把尚未落实的少量 `OPEN` 发言注入下一次融合/起草/合稿/Step 3 各工种与文案（每条截短、最多 12 条），落实后标 `APPLIED + applied_in`；Step 1 中人类对融合的发言会作废旧融合预览并强制按新发言重融合；`data/angle_cards.yaml` 抽卡视角池由每维度 24 扩至 **48 张（30 常规 + 18 狂想）**、四维共 192 张、每维 10 个设计轴，抽卡去重逻辑不变、纯静态数据不增 token。新增 `tests/test_l1_design_and_notes.py`（4 项），本轮 L1 相关 67 项 + `test_model_library_and_fixes` 10 项 + 定向复跑 7 项通过；旧真实会话可正常生成三张设计图。
- **下一阶段任务：L1→L2→L3 验收契约分层与动态调标**（设计约定与实现清单见 `docs/12_20_l1_l2_l3_acceptance_contract.md`）：
  L1 只输出带强度标签的验收意图；L2 把 L1 意图编译成带源文溯源的 `acceptance_contract`，替换当前 `se_contracts/context.py` 将 L1 AC 直接透传为任务验收标准的做法，并与场景/检查注册表/阈值一起冻进新版 `acceptance_basis`，独立 QA 按契约验收；L3 只按当前契约生产与举证，遇标准问题只能提交带证据包的 `criteria_change_request`，不得改契约/场景或自批。**L2 在 L1 预授权包络内（澄清/收紧、等价测量替换、`[TARGET range=..]` 范围内任务级微调，且不触碰 HARD/发布硬门/必做范围与覆盖、自动批准次数不超上限）可自主批准，无需人类逐次知情或审批；但必须显式启用策略、经 0-Token 包络校验、全程留痕（`auto_approver` 不得冒充人工）并在发布报告展示验收保真摘要，人类可事后审计/撤回。** 超出包络（放宽/删项/降硬指标/超范围）必须人类审批；只有 L3 反复失败且证据表明确属 L1 意图矛盾或不可实现时，才由 L2 走 Delta RFC 修改 L1。当前进度：L1 验收意图标记、L2 契约编译（v3）、L3 CCR 协议、自主包络策略、CCR 三项边界（人工签名版本化撤回、等价测量独立复核裁决、L1 矛盾 CCR 自动回流 Delta RFC）已完成；真实付费模型全链路收敛仍未完成。
- **全量回归与 UI 现状**：
  - `python tools/test_gate.py full --jobs 8`：**107 模块 / 106 通过 / 1 失败（`test_model_pool` 2 项本地模型配置夹具缺失：`.deliberation/_runtime_settings.json`、`.orchestrator/_qa_settings.json`）；1080 ran / 16 skipped / 2 failures / 0 errors**。与上一轮 106 模块 105 通过（1069 ran / 16 skipped / 2 失败，同为本地模型配置夹具）对照，新增 `test_ccr_boundary_flows` 11 项全过，无新增失败或错误；Web/Godot 跳过项为本机夹具或 CLI 环境边界（本机无 Godot 4 CLI，Godot 真实入口测试 skipped，契约/回放可运行测试通过）；
  - 前端断言测试通过（`node tests/ui_truth_frontend.test.mjs`、`node tests/test_arch_viz_frontend.mjs` 641 项）；
  - L3 执行控制台、执行实时大屏（`frontend/screen.html`）、L2 拓扑/泳道与 Studio 顶栏已完成 Quiet Card Table 暗色体系美化与 `arch.risks` 字典可读化，经 `1440×900` / `786×900` 实机浏览器复验零控制台报错；
  - 新增独立全屏**架构关系画布**（`frontend/architecture.html` + `architecture.css` + `architecture.js`，入口 `/architecture/` 与 L2 顶栏「独立架构画布 ↗」）：支持自由拖动模块并实时重排正交圆角连线、光标锚定滚轮缩放与平移、点击模块/小任务在右侧按需滑出全中文详情与实时状态面板，已通过 `tests/test_architecture_standalone.py` 与实机浏览器交互复验。

## 4. 协作规矩

- **分支**：所有改动推 `new-SE`；推前先核对远端头，有新提交先整合再推；
不直接动 `main`。
- **提交说明三段**：逐项列；未到项；当前卡点与下一步。
只推已验证的改动，半成品留本地并在说明中标注。
- **密钥**：只经环境变量注入，绝不进仓库、日志、提交说明。
⚠️ 已知问题：`orchestrator_runtime.yaml` 当前 `api_key` 已清空为 `""`（走 `api_key_env: "MAGPIE_API_KEY"`），但历史提交曾含明文密钥，仍待负责人完成密钥轮换；不要再往任何配置文件里写明文密钥。
- **不绕过**：不改数据库、不锁场景、不降验收标准来维持全绿；
碰到问题修问题，重大架构/验收标准变更先报负责人。
- **证据口径**：汇报区分 mock/桩证据与真实 API 证据；
「组已合流」≠「整链可发布」；虚拟验证不算真跑。

### 4.1 反膨胀与防踩坑硬规矩（AI 与成员强制遵守）

- **严禁“零冲突并存”造第二套轮子**：新增契约、CCR、审批、迁移、校验或 HTTP 路由前，必须先全仓检索是否已有同类实现；**只允许改造/合并进既有单一实现，禁止起新字段名或新路由并行共存**（历史教训：12-21 同日落地两套 CCR/验收契约导致 G2 重发布丢字段 fail-open；2026-12-24 已完成彻底清理，平行模块与 5 条冗余路由均已删除并由 404 测试锁死）。
- **严禁无 Git 历史快照覆盖与巨型提交**：所有合入必须基于 `origin/new-SE` 增量提交，禁止把脱离 Git 元数据的整文件“重构覆盖版”直接推主线覆盖他人修复；单次提交/PR 尽量控制在 **≤800 行有效代码**，大改动必须拆小 PR 逐批合入。
- **禁止“正则反驳 LLM”与通用层游戏硬编码**：可确定性判定的条款（回放、符号、入口、数值范围）必须由确定性门前置判死并标明事实，**禁止再往 `se_contracts/level2_qa.py` 追加中文措辞正则去和 LLM 吵架**；严禁往 `orchestrator/`、`execution_plane/`、`se_contracts/` 写死单个游戏的状态名、推进量或题材特判。
- **克制巨石膨胀与摘要互锁**：`execution_plane/service.py`、`orchestrator/engine.py`、`se_contracts/scenario_runner.py` 已严重巨石化，严禁继续往单文件成百上千行堆砌，新逻辑先拆独立模块；**新增 `*_sha256` / `*_digest` / `*_generation` 硬阻断门必须先论证必要性**——仅「最终发布树、批准场景、必做组集合」作为不可变发布硬门，批次标签、临时运行参数、重启配置等过程态严禁与不可变摘要互锁。
- **单测环境自包含**：新增/修改测试严禁隐式依赖本机 gitignored 配置（如 `.studio_engine_plugins.json`、`.orchestrator/_qa_settings.json`），涉及引擎插件或模型设置的测试必须显式传入或使用临时隔离目录。
- **目录归档纪律（禁止根目录散落文件）**：所有 API 测试报告、阶段审计与修复记录统一写入 `docs/reports/`；经真实 API 全链 `RELEASED` 的可运行成品统一归档至 `release/<html5|godot>/`（禁放 Mock 产物）；面向人类的新人/展示项目全景说明维护在 `herme/`。严禁再往仓库根目录丢散落 `.md`/`.txt` 报告或重复目录。
- **UI 与视觉统一规范（强制）**：后续所有 AI 与成员修改或新增任何前端页面（`studio_frontend/`、`deliberation_frontend/`、`frontend/` 及新页面），**必须遵循** [`docs/ui_design_system.md`](docs/ui_design_system.md)（唯一视觉标准，以 L1「沉静卡牌桌」Token、五态语义动效、常驻错误提示与 4 项核心信息原则为准；严禁硬编码角色数量、把过期 `RUNNING` 标成绿灯、裸抛原始 JSON 或新建平行主题文件）。
- **垂直可玩切片与检验去重（2026-12-29 定版）**：L2 建图必须按玩法闭环垂直切片（同切片包含程序+叙事+美术+音频），最小人类可验收交付单元是「完整可玩切片」而非工种孤岛；按 `target_dev_hours` 动态控制任务量（60 秒小游戏 ≤4–6 组），禁止再按工种硬拆。组级只保留 0-Token 确定性快检（文件规范/规则回放/编译冒烟/跨模块接缝静态门），最终总装后统一做一次 QA-FINAL 真实入口 + 人工审核；L2 不再对 L3 已人工审核项重复抽检（`human_spot_check: []`）。
- **禁止静默兜底与模型/返工防呆（2026-12-29）**：L2 架构师默认 `fallback: error`（失败先探活切模、仍失败显式报错），禁止静默 `deterministic_fallback` 或旧存档回灌；`INTEG-RUNTIME` 等大包返工必须携带上一版被拒原文并走增量补丁合并（只改出错文件、其余自动继承）；推理字符护栏默认 36,000 字（`SE_EXEC_AI_REASONING_GUARD_CHARS` 可调/关闭），`finish_reason=length` 立即失败切模，推理失控/纯推理超时最多重试 1 次，禁止同一坏模型死磕 3×240s；测试必须隔离 `SE_MODEL_POOL_PATH`，不得写本机模型池。

### 4.2 三级验证漏斗（不必每次减法都跑全链，也严禁攒几万行不测 API）

- **L0 虚拟门禁（0 元，每次提交必跑）**：定向单测 + 全量 `tools/test_gate.py`。
  - **适用范围**：删除死代码/休眠治理模块、合并重复路由、拆文件重构、前端/UI/文档修改。此类纯结构减法 **不需要跑真实 API**，L0 全绿即可合入。
- **L1 迷你 Canary 真 API 冒烟（低成本、3–5 分钟，改主链行为必跑）**：固定极简项目仅跑 **2 组（`TECH` + 1 个最小 `SYS` + 1 次真实 L2 QA）**。
  - **适用范围**：改动 LLM 提示词（`context.py`）、LLM I/O 协议/超时/解析（`se_llm/`、`ai.py`）、L2 QA 判卷（`level2_qa.py`）、回放运行时（`scenario_runner.py` / `rule_runtime`）、E1/E8 回执同步协议。用于提前抓真实模型格式/截断/超时/摘要漂移，**无需每次跑完整 8 组**。
- **L2 完整全链真 API 验收（里程碑级，冻结期集中跑 1 次）**：完整 L1→L2→L3→真实入口→`RELEASED`。仅在阶段性收敛或发布候选时统一执行；真跑期间主线冻结无关新特性，避免边跑边叠大改。

### 4.3 成员权限与三层负责人权责（严格按 GitHub ID 绑定）

- **唯一写代码与合入权限（仅限三人）**：本仓库产品源码、契约、配置与 `new-SE` 推送/合入权限**仅限以下三位核心负责人**：
  - **L1 设计/讨论层负责人 + L2 阶段全链验收官（`Napori232`）**：负责 `deliberation/`、`deliberation_frontend/`、`data/`、`herme/`、`release/`，并统筹冻结窗口后的 L2 完整全链真 API 验收与放行；不跨界改 L2/L3 调度与执行逻辑。
  - **L2 编排层负责人（`osjkasi`）**：负责 `orchestrator/`、`frontend/`（编排/架构画布）、`studio/`。掌管架构 DAG 拆解、CPM 排期调度、R-02 切片与 E12 减重、E1/E8 对账、**单一**验收契约 + 跨模块 XINTEG 接缝治理与独立复验入口；不再叠加平行休眠治理子系统。
  - **L3 执行层负责人（`bornshine`）**：负责 `execution_plane/`、`plugins/`、`tools/`。聚焦生产/审校/修复收敛、总合流、引擎插件（HTML/Godot 一致性）、真实入口门、模型熔断与 L1 迷你 Canary 脚本；不得绕过 L2 验收依据。
- **其余人员与测试角色——仅测试权限（只读禁改）**：除 `Napori232`、`osjkasi`、`bornshine` 外，仓库其他成员（如 `yuhshan1`、`Febro886` 等）、测试同学及测试执行代理/AI（如 DSH）**仅具备运行测试、记录日志、提报缺陷与归档测试证据的权限**——**严禁直接修改产品源码、单元测试断言、契约/配置文件或向 `new-SE` 推送代码**；发现任何问题一律按 §4.5 输出报告交由对应层负责人修复。
- **共享底座 `se_contracts/` 与 `se_llm/`（跨层宪法，双签合入制）**：任何修改 `se_contracts/`（契约/提示词/回放/L2 QA）或 `se_llm/`（传输/超时/解析）的改动，**必须经受影响的对应层负责人（`Napori232` / `osjkasi` / `bornshine`）共同确认**再合入 `new-SE`，并按 4.2 走对应验证级别。
- **当前阶段总原则**：全链稳定 `RELEASED` 之前，**冻结所有非必需治理新特性**，优先做减法（合二为一、削弱过程态摘要互锁、拆巨石、稳模型底座）。

### 4.4 标准迭代与提测工作流（Freeze-Fix-Canary-Verify 闭环）

> 历史教训：此前「各自随意往 `new-SE` 推大改（顺带加新特性）→ `Napori232` 集中跑全链 API → 一次爆 15~20 个问题 → 测试期间远端又塞新提交打废基线」导致修复永远追不上新增故障。此后所有轮次强制执行以下 5 步闭环：

1. **Step 0 · 锁范围 & 冻特性**：每轮开始前只锁定 **本轮要清零的 P0 清单**，明确指派唯一责任人（`Napori232` / `osjkasi` / `bornshine`）；**修复轮期间严禁往 `new-SE` 夹带任何无关新特性或新治理框架**。
2. **Step 1 · 开发者自检准入（不达标不提测）**：
   - 按 4.1 控规模（单 PR ≤800 行、按目录边界提交、动 `se_contracts/` 或 `se_llm/` 必双签）；
   - **提测硬门槛**：纯结构/减法改动，开发者自跑 **L0 全量门禁全绿**；凡动提示词、QA、回放、回执、模型路由的改动，开发者必须自跑 **1 次 L1 迷你 Canary（2 组真 API，3–5 分钟）** 并在提交说明贴通过证据。**绝不把漏导入、fail-open、格式崩等低级问题留到最终全链测试**。
3. **Step 2 · 冻结 `new-SE` 测试窗口**：本轮 P0 全部过准入门禁合入 `new-SE` 后，锁定测试基线 commit（可打 `rc/YYYYMMDD` 标记）。**在全链测试出报告前，其他人暂停往 `new-SE` 推送新提交**（新改动先留各自本地分支），杜绝“边测边变基线”。
4. **Step 3 · 集中全链 API 核销（`Napori232` 主导，可指派测试角色按 §4.5 执行）**：只测冻结基线，报告只聚焦三件事——① 上轮 P0 逐项核销（PASS / 仍红）；② 新暴露问题按 P0/P1/P2 分级并直接点名唯一责任人（`Napori232` / `osjkasi` / `bornshine`）；③ 明确放行或打回。跨层分歧/重大契约变更一律停手交人类拍板，禁止 AI 或测试角色自行改代码修绿。
5. **Step 4 · 放行或滚入下轮**：全链 `RELEASED` 且 0 P0 即归档成品与报告、解冻主线；仍有 P0 则只针对 P0 回到 Step 0，**P0 未清零前持续冻结新功能**。

### 4.5 接到「跑 API 测试」指令时的标准执行 SOP（给测试人员与所有 AI）

收到“跑 API 测试”时，**先按以下 6 步执行，不满足前置条件直接暂停汇报，不得硬跑**：

1. **确认档位与权限**：明确本次是 **L1 迷你 Canary（2 组，3–5 分钟）** 还是 **L2 完整全链验收（冻结基线冲 `RELEASED`）**；未指明时默认先问清或先跑 L1 Canary。测试执行者无源码修改权限，全程只读观测。
2. **核对基线干净**：执行 `git status` 与 `git rev-parse --short HEAD`；L2 全链测试必须跑在**已冻结、无未提交脏改动的明确 commit**（或在独立隔离 worktree 切出该 commit），记录精确 commit SHA。
3. **先过 L0 门禁**：未通过定向/全量 L0 虚拟门禁（含导入与单测检查）禁止进入真 API 消耗额度。
4. **隔离运行**：必须使用全新隔离 `runtime root`（如临时目录，不污染仓库与生产状态），密钥仅经环境变量注入，**严禁在测试过程中修改源码、改 SQLite、锁场景或降标准来“修绿”**。
5. **止损护栏**：单组同错误码/同指纹连续 2–3 波无进展或外部网关持续 502/429 时立即停波止损并保留日志，不盲目空烧预算。
6. **标准交付报告**：报告固定写入 `docs/reports/`，只写清 5 项——① 测试 commit SHA 与档位（L1/L2）；② 上轮 P0 逐项核销结果；③ 用量/耗时/最终状态（`RELEASED` 或卡点）；④ 新问题清单（按 P0/P1/P2 分级并唯一指派 `Napori232` / `osjkasi` / `bornshine`）；⑤ 证据路径（日志/SQLite/隔离仓），**严禁自行改代码，交 `Napori232` 与对应负责人排期修复**。

### 4.6 L2↔L3 对接合作规范（接口、时序、交接物与故障归属）

> 本节依据 `docs/reports/` 的分层检验（12-19/12-20）、首次真实 API 全链发布与后续修复（12-21~24）沉淀。关键提交：契约/包络/场景/返工 `02de979`、`cc46f9d`、`1347e05`、`718a796`、`6c071a6`、`7d5b214`、`d426279`、`7d548b2`；回执/投影/授权 `e05b61b`、`0b57213`、`9138385`、`ff59155`、`81f57ba`、`52191ad`；入口/接缝/联调 `8814cdf`、`2a20609`、`7e498d2`、`fde4b0c`、`665a5a5`、`a7373ce`。一句话：**L2 定标准、发授权、做裁决与投影；L3 按标准生产、合流、自检并交证据；双方只认同一份冻结计划与验收依据，只经契约和协议对接。** 本节是 L2/L3 联调与返工的强制流程，与 §4.3 权限、§4.4/§4.5 测试纪律并用。**适用范围：以 `integration_owner=execution`（L3 总合流 + `published_plan`）为正式路径；`integration_owner=orchestrator` 的 legacy L2 E8 分支仅兼容旧项目，不得作为新链联调口径或发布证据。**

#### 4.6.1 权责与唯一事实源

| 角色 | 只负责 | 不负责 / 禁区 |
| :--- | :--- | :--- |
| **L1**（`Napori232`） | 冻结 `HandoffBundle`、定义游戏需求与带强度标记的验收**意图**；变更只走新 handoff 版本或 Delta RFC；`Napori232` 同时是 L2 阶段全链验收官（§4.3） | 不以 L1 身份直接操作 L2/L3 运行态、计划、回执或投影；不把需求缺陷留给下游“凑绿”；验收/放行仍按 §4.3 权责走 |
| **L2**（`osjkasi`） | 编译并冻结验收契约、场景与 `acceptance_basis`；发布 `published_plan`；G2 场景审批入口、按组发 E1、对账 E8 与返工、独立 QA/复验、状态投影、发布后回写 | **不生产游戏内容**；不直接改 L3 库/回执/候选提交；不接受不匹配当前依据的 L3 报告；`auto_approver` 不得冒充人工 |
| **L3**（`bornshine`） | 接管发布计划、按授权生产与总合流、接缝核验、QA-FINAL、真实入口执行、`FinalDelivery`/回执与隔离仓发布硬门 | 不自己定义/放宽验收标准；不绕过 L2 的权限与回执直接进入完成态；不把 mock 或日志当发布证据 |
| **共享底座 / 测试角色** | `se_contracts/`、`se_llm/` 改动双签（§4.3）；测试角色只读运行、留证、报问题 | 测试角色及非三位负责人不修源码/断言/配置修绿；跨层分歧停手交人类 |

- **唯一计划**：L2 发布的 `published_plan`（`plan_version`、`plan_sha256`、`groups`、任务/边、`acceptance` 等）；L3 经 `adopt_published_plan_graph`/`validate_published_plan` 接管到自己的会话图，**不得另建平行任务表或组清单**。
- **唯一验收依据**：新项目用 `acceptance-basis/v3`（编译后 `acceptance_contract`、逐任务 AC、检查注册表与阈值、经 G2 批准的 `scenario/v1`/`seam_scenario/v1` 清单及摘要、组规则、会话/交接摘要）；L3 的 QA-FINAL 与发布门都校验它，L2 只按它验收。
- **唯一授权/交付通道**：`exec-protocol/v2`（HMAC-SHA256 `mac` 信封 + 内容寻址 `ArtifactBlobStore`，spool 共享目录或 HTTP 桥）。L2→L3 路由为 `group_dispatched`（**E1 是按组授权**，不是任务清单；任务表/handoff 由 L3 预载）、`task_package_tech_result`、`project_review_result`、`execution_control`、`ccr_decision`；L3→L2 路由为 `task_package_delivered`（E8 交付）、`criteria_change_request`、`execution_integration_receipt`、`execution_status_report`。委托模式下 E8 必须带逐组合流回执 `merge_audit_receipt`；L2 回 `TECH_ACCEPTED`/`TECH_REJECTED`/`SUSPENDED_REQ_DEFECT`。交付含 `QaFinalReport`、`total_seam_receipts`、真实候选提交/树；`l2_keeps_e8_gate=true` 是旧 E8 独立验收兜底，不能据此跳过委托回执校验。
- **唯一完成证据**：隔离 Git 中的真实 `candidate_commit`/树与 `FinalDelivery`、匹配当前计划/依据/审批/返工代次的签名回执；**HTTP 200、模型自述、测试桩均不是完成证据**。只有 L2 投影 `RELEASED` 才算项目发布；L3 不得自行宣告整链 `RELEASED`，L2 也不得代替 L3 改其状态库。

#### 4.6.2 标准对接时序（每轮都按序，不得跳步）

| 步骤 | 责任方 | 必须完成的事实与交接物 | 通过条件 / 阻断规则 |
| :--- | :--- | :--- | :--- |
| **0 联调准备** | 双方 | 锁定干净基线 commit；各自过 L0；新建隔离 runtime root；确认 L2/L3 均为 live 配置、模型/备用模型真实可用且 provider 与网关 `/v1/models` 一致 | 不干净、模型不存在或仍指向旧桩配置不开跑；**配置格式自检通过 ≠ 模型可用/链路可跑**（12-24 全链脚本硬编码过期模型名，Step 1 后 Step 2 即 404 `ERR_STEP2_DRAFT_FAILED`） |
| **1 冻结计划与依据** | L2 | 过 G1 → 架构规划 → 编译验收契约 → 生成 `acceptance_basis/v3` → `publish_plan`（含 `seam_contract`/`seam_checkpoints`/`trusted_seam_runner_digests`） | 产出可校验的 `published_plan` 与 `plan_sha256`；无计划不派单 |
| **2 场景预备与 G2** | L2（独立 `ROLE_QA_INTEG`）+ G2 审批人 | 正式项目首次派发先在锁外准备场景并返回 `scenario_approval_required`+`manifest_sha256`+逐文件摘要（HTTP 202 异步作业须轮询 `control-jobs/<id>`）；人工提交 G2 `approve_scenarios`（含 `manifest_sha256`、`actor`）；L2 按实际字节复验后重发布计划 | 冻结场景字节与清单；**重发布必须保留接缝字段**（12-21 集成曾漏接缝契约/检查点/信任摘要致接缝回执为 0，`d426279` 修复）；缺 G2 批准、缺场景文件或摘要漂移即阻断，不得先派单后补 |
| **3 E1 派发与 L3 接管** | L2→L3 | L2 按组签发绑定当前 `plan_sha256`、`acceptance_basis_sha256`、批准记录的 E1（`authorization_id`/`group_id`/`revision_seq`）；L3 以 `event_id+digest` 幂等校验并 adopt 计划图、写入 `dispatched[gid]`/`acceptance_binding` 后回执确认 | L3 未知任务、缺组、子集、`null` 一律结构化拒绝；**完成范围由 `published_plan` 的必需组全量推出，`expected_groups` 必须等于当前计划必需组（可选组按 ReleaseContract 规则）**，`set_expected_groups` 仅显式设置入口且须与计划一致；不一致时不生产、不完成 |
| **4 组内生产、审校、总合流** | L3（L2 独立 QA 为外审） | 任务在隔离工作区按写域生产 → L1 确定性检查 → 独立 QA → 主线程串行合入 → `TotalMerger` 总合流（两阶段提交 + `reconcile()` 恢复）；产生逐组合流回执与 `total_seam_receipts`；激活须显式人类 `approved_by`/`audit_id` | 组级必须 `MERGED` 且回执齐全、无 `DIRTY` 残留；打回只重开被点名组/失败任务，依赖闭包与下游组标 `DIRTY` 复验，**不整组连坐、不长期依赖 `solo_passed` 免责**；`DIRTY` 复验复用存量授权载荷，已 `MERGED` 组内容仍不可变（`9138385`）；不得无审批自动激活 |
| **5 QA-FINAL 与真实入口** | L3（`total_merger`/`run_qa_final`） | 所有必需组 `MERGED`、`_completion_blockers` 清空后才能 `declare_complete`→`run_qa_final`；执行确定性契约检查、独立 L2 QA、构建/冒烟、**真实入口**（HTML 浏览器可玩 `playing → won`；Godot 本机引擎无头主场景 + 终局断言）与接缝终局核验 | 只接受 `PASS` 交付；`REJECT` 才可按范围打回；`NO_VERDICT`（证据不全/传输失败等，`retryable=true`）**不判质量失败、不自动返工**，按 `blocking_reasons` 补证/恢复/升级人工；任何失败态都**不得再调 `accept_total`** |
| **6 E8 交付与 L2 对账** | L3→L2 | L3 交付 `FinalDelivery`+合流回执+`QaFinalReport`+接缝回执；L2 `receive`/`sync` 对照当前计划、验收依据、批准场景、候选提交/树与返工代次 | 匹配才接受并投影组状态；回执非法/缺摘要/候选或契约漂移→拒绝或结构化错误，由 L3 重投新包/新候选提交/新回执；**旧回执留档不复用**，禁止手改摘要/账本。回执绑定冻结候选清单 `artifact_manifest_sha256`（补发不得按 live 摘要重算，`ff59155`）；缺回执经 `resend_request` 由 L3 即时补发（`81f57ba`），重铸失败 `DELEGATED_RECEIPT_REMINT_FAILED` 时由 L2 重派新 E1（`52191ad`）。对账/投影自愈仅限上游回执验真且产物/范围未变（授权/回执/基线漂移），同一问题最多 2 次后升级人工（`e05b61b`/`0b57213`） |
| **7 打回、返工、再授权** | L2→L3 | 显式范围内在 L3 接口 `reject_total`（或组/单包 `TECH_REJECTED`）→ 递增 `rework_generation`、置 `REWORK`/按失败子集重排；L2 调 `execution/sync` 生成 `REWORK_REQUESTED` 的新 E1 与授权；L3 仅对受影响组/任务重产并重走 4~6 | **只 `reject_total` 不同步/不重新授权，L2 不会自动重派**；受影响组须有新候选提交、新代次、新回执（旧代次报告留档不可复用）；L2 撤回旧投影并保留审计；重派须匹配 `release_rework_receipt` |
| **8 发布硬门与留档** | L3 发布门 + L2 | L3 校验必需组、QA-FINAL 真实入口、`ReleaseContract`（`approval_id`/`plan_sha256`/引擎/场景摘要/清单等）、Git 树与标签在同一引用事务内完成；L2 依据权威回执投影 `AWAITING_RELEASE→RELEASED`；报告入 `docs/reports/`，真跑成品才归档 `release/` | 证据不齐不打 tag、不投影 `RELEASED`；mock/桩只能证明机制，**不得作为发布证据**；发布后任何返工都撤回旧投影并重新走流程 |

#### 4.6.3 变更、CCR 与升版纪律

- **标准只能由 L2 经 G2/契约变更**：L3 发现契约不可实现/自相矛盾时，只能提交带签名、结构化 `failure_category`/`failing_symbol_or_path` 与证据的 `criteria_change_request`，相关任务阻塞在 `AWAITING_CCR_DECISION`；L3 不得自批、不得静默改阈值/场景/验收。
- **包络内自治必须显式开启且可审计**：只有显式启用 `envelope_policy` 且经 0-Token 校验可证明属于原 TARGET 数值微调/收紧等包络内动作，L2 才可自动批准并记 `auto_approver`（默认关闭/Shadow）；放宽、删项、降 HARD 指标、改场景或范围、等价测量复核超界一律人工 G2/G3。SYS/场景类 CCR 人工批准后仅进入待 G2 重冻结，不得直接生效。
- **L1 意图矛盾走 Delta RFC**：L2 产出新 handoff 版本/新规格，不逼 L3 在下游“凑绿”；任何升版/改需求/改验收都必须 **版本 +1、重新冻结与批准、重新签发 E1**，旧依据下未完成/已完成的回执按依赖闭包失效；受影响组 `REWORK_REQUESTED`，不得覆盖已批准场景字节。禁止 L3 因返工失败自行提阈值或让 L2 代替 G2 改场景。
- **确定性事实优先于模型自述**：可由注册表、场景回放、入口契约实测判定的条款（HARD、TARGET 数值区间、建议项）由 0-Token 确定性门裁决并覆盖 QA 的自由文本结论；不可编译的契约项须显式标 `uncompiled`，QA 不得以措辞推翻确定性结论或失败事实（`d426279`/`7d548b2`）。

#### 4.6.4 异常归属与标准处置（禁止绕过）

**总则**：先找“被破坏的第一条不变量”，按事实定唯一主责并修根因，禁止用副作用修补掩盖症状；跨层争议或需改验收硬门时停手交人类裁决。

| 现象 | 先核对 | 主责与标准动作 |
| :--- | :--- | :--- |
| 计划缺组/未知任务（如缺 `TG-INTEG-RUNTIME`、`XINTEG-*`）；L3 可少组合流或完成 | L2 `published_plan`/E1 与 L3 adopt 后的会话图、`set_expected_groups`、完成 blockers | 计划缺失→L2 修图并重新发布/授权；L3 未接管或接受子集→L3 修为必须完整 adopting 且拒绝子集/null；不带病继续 |
| 回执/清单/候选哈希不一致、旧摘要或 `candidate_commit=null` | plan/basis/approval id、manifest/package 摘要、候选 commit/tree、返工代次 | 生产或候选信息问题→L3 重打新包、新候选、新回执；对账/验签问题→L2 修对账/签名；禁止手改 SQLite、manifest 摘要或旧回执 |
| 场景缺失/每次随机重著/161 字节摘要漂移；QA 已批场景与执行不一致 | `scenario_bundle` 清单/摘要、G2 批准记录、组级 L2 QA 实际场景 | 场景作者化/清单绑定/审批缺失→L2 修场景预热、单源冻结与 manifest 校验；L3 停止合流并等待；不得每次合流临时重写或跳过 |
| QA-FINAL 的 `FAILED`/`REJECT` 与 `NO_VERDICT` 混淆；HTTP 200 却业务失败 | 响应 status/verdict/`blocking_reasons`/`retryable`、真实入口证据、QA 报告 | PASS 才继续；REJECT（`ERR_TOTAL_QA_FINAL_NOT_PASSED` 等）由 L2 定范围返工，L3 在新树/新代次修内容重跑；NO_VERDICT/传输失败不得计返工、不得打回组，按可重试语义补证/换可用模型/升级人工；`release_blockers` 与业务状态不一致由 L3 修状态同步 |
| 接缝回执缺失/`SEAM.*` 失败/只静态 PASS | `total_seam_receipts`、runner/env digest、批准接缝场景、L2 本地复跑 | L3 修接缝产物/合流台账与回执；L2 对 HARD 接缝本机独立复跑并拒绝不一致；不得空壳 PASS、不得以 mock 接缝或跳过回执放行 |
| 429/超时/404 模型、非 JSON、流式截断、模型名过期 | 真实请求日志、网关模型列表、实时 roster/fallback、错误分类 | 生产调用→L3；L2 QA 调用→L2；配置过期→配置归属方。记录模型身份与换模型原因，走退避/熔断/降级备用再人工升级；**不得把传输错误记成内容 FAIL，不得静默改用桩**；同错误指纹 2–3 波无进展立即止损 |

**一律禁止**：为过门禁直接改 L3 SQLite/`.se-total.json`、回执/摘要、批准场景、`acceptance_basis`；少传/清空 `expected_groups` 或绕过人工门；运行中偷换 roster/模型不记录；把测试桩/伪造回执/空实现/骨架当真实交付；以 HTTP 200、UI 自述或“组已合流”替代真实发布证据。曾经出现的“多处 200、5/6 组合流却核心未接入、靠手改账本续跑”（12-19 检验）即为反面教材。

常用机器阻断码（以代码常量为准，`service` 可能包装为 `ERR_EXEC_CONFLICT` 或机器失败对象，应按原因链判责）：`ERR_ACCEPTANCE_BASIS_UNAPPROVED`、`ERR_ACCEPTANCE_SCENARIO_DRIFT`、`ERR_ACCEPTANCE_CONTEXT_DRIFT`、`ERR_TOTAL_DIRTY_PACKAGES`、`ERR_SEAM_RECEIPTS_MISSING_OR_FAILED`、`ERR_L2_SEAM_RERUN_DISAGREEMENT`、`ERR_TOTAL_QA_FINAL_NOT_PASSED`、`ERR_TOTAL_MOCK_NOT_RELEASABLE`。

#### 4.6.5 联调交接单（缺项可退回）

提出联调、移交缺陷或要求对方复验时必须一次写清下列事实，避免“只看一句报错”跨层猜责：

```text
项目 / 目标组：project_id / group_id / 期望阶段
冻结基线：commit SHA（L2、L3 各自工作树干净）+ plan_version + plan_sha256
验收依据：acceptance_basis 版本/摘要 + 批准的 scenario manifest_sha256 + 验收契约版本
授权与代次：authorization_id / E1、E8 事件或回执 id / rework_round 或 generation
当前事实：期望状态 vs 实测状态 + 结构化业务错误码 / verdict / blocking_reasons / retryable
证据：隔离 runtime root、日志、隔离仓 commit/tree、QA 与接缝回执路径、真实/桩模型身份
请求事项：唯一主责人（Napori232 / osjkasi / bornshine）与期望动作（修复 / 复验 / G2/G3 裁决）
```

#### 4.6.6 联调验证与交接门槛

- **跨层改动先补契约级测试**：任何改动 E1/E8 载荷、发布计划、回执、场景清单、状态投影或协议字段，除单测外必须有跨层测试驱动**真实 HTTP/spool、L2 编排器、L3 执行层与 TotalMerger、隔离 Git**；模型可替换为桩但须明确标注，真实入口（浏览器/引擎）与 Git 不得打桩。参照 `tests/test_single_chain_release_e2e.py` 的结构，不以假通道/假状态自证。
- **三级推进**：提交前 L0 全量绿 → 改提示词/QA/回放/回执/模型路由必须 L1 迷你 Canary 真 API 通过 → 里程碑候选才在**冻结基线**上跑 L2 全链真 API。`docs/reports/` 写清 commit、档位、P0 核销、用量/耗时、最终状态与证据路径（§4.4/§4.5）；mock/夹具/单测通过不等于真实 API 收敛。
- **证据分级**：夹具/mock 只能证明机制；服务启动、HTTP 200、仅直调脚本都不等于真实入口。真 API 报告须写清模型/预算、实际入口强度（HTML 浏览器点击 vs Godot 无头直调 `se_drive`/输入注入差异）以及未覆盖流程（如仅验证单步“游玩→胜”、未做人工全流程试玩）。
- **每次对接修复完成以可复验产物为准**：L2/L3 双方各自在交接单更新结果（通过/仍红+证据），只有满足本节时序中“通过条件”的才可置 done；共享契约或角色/路由/门禁变更须同步更新 §2.1、第 3 节和本节，并随代码同一提交推送。

#### 4.6.7 历史事故对照（复盘与回归用，规则见上文）

- **计划漏组 / L3 自建任务表（12-19）**：E1 漏联调组而 L3 自建 6 组，导致 E1 永不派发 → 发现缺组先核对 `published_plan`/E1 与 L3 adopt 结果，禁止少组合流或各自维护组清单。
- **场景与契约双源（12-19~23）**：场景每次随机重著、批准清单未随合流传递、回放运行时与真游戏各一套（9 个回放场景通过而 `{lt:3}` 在真实游戏不触发）→ 单源冻结清单 + v3 契约 + 注册表确定性结论优先，G2 重发布必须保留接缝字段。
- **回执漂移与补发死锁（12-20~23）**：同包快速返回旧回执、头提交漂移后仍复用；缺 `merge_audit_receipt` 时重派与补发都卡死；补发按 live 摘要重算失败 → 回执绑定冻结项目清单、只复用匹配当前验收依据的新回执；补发/重铸失败要有显式 `resend_request`/新 E1 出路（`ff59155`/`81f57ba`/`52191ad`）。
- **无界返工与连坐（12-19~22）**：不设上限导致同一指纹 47 代；PASS 后“发现→追问→自动重跑”仍空转；单点失败被脚本扩至全部 8 组打回 → 只重开点名组、依赖闭包标 `DIRTY`、代次递增且受重试上限/无进展熔断约束（`v6.6`、`7d5b214`）。
- **假绿与证据不足（12-19~24）**：多处接口 200、5/6 组合流但核心未接入、靠手改账本续跑；mock 808 项通过时仍有 L3-1~13 未修；真 API 发布只验证了单步游玩→胜，未做人工全流程试玩 → 只认必需组全量合流、真实入口与发布硬门，报告必须明示证据强度与未覆盖项。

### 4.7 代码规范（由高频踩坑提炼，PR 审阅硬门）

> 以下每条均来自本仓库真实事故与代码扫描，所有负责人与 AI 新增/修改代码必须逐条自查；违者直接打回，不予合入 `new-SE`。

1. **必须走统一模型池，严禁硬编码模型名或绕过模式校验**
   - 所有模型选择、槽位映射、`live`/`mock` 模式判定与 `fallback_model` 路由**必须经 `se_contracts/model_pool.py`（`ModelPool` / `resolve_pool_mode`）与 `model_library.py`（`ModelPoolStore` / `resolve_all_layer_routing`）**；
   - **严禁**在业务代码、默认值或运行脚本里硬编码具体模型字符串或绕过 `/models` 存在性校验（历史教训：`tools/run_fullchain_godot.py` 硬编码 4 个已下线模型，导致 2026-12-24 L1 Step 2 直接 HTTP 404；扫描发现 `execution_plane/ai.py`、`escalation.py`、`architecture_planner.py` 仍残留硬编码模型名，后续触及须一并迁入模型池）；
   - 必须遵守禁用模型黑名单（`qwen3.7-plus`、`deepseek-v4-pro`）及**跨家族独立性硬约束**（`producer`、`reviewer`、`total_qa`、`merge` 不得同源自审，`fallback_model` 同样受限）；
   - `mock` 模式必须显式开启，配置冲突须抛 `PoolModeError`，**严禁静默把 `live` 降级为 `mock` 或用桩冒充真跑**。
2. **所有 LLM/网关 HTTP 请求必须走 `se_llm/http_limits.py`**
   - 禁止新增裸 `urllib.request.urlopen()` 无界读包调用；必须使用 `open_http_request` + `read_body`（带总时长 deadline、字节上限与分块读取）及带超时的信号量；
   - HTTP 200 空正文（reasoning-only）按传输失败重试；`finish_reason` 为 `length`/`max_tokens` 或顶层 JSON 未闭合时必须抛 `ModelJsonError`，**严禁静默提取内嵌子 JSON 对象**；
   - 推理型模型须显式支持 `reasoning_effort` 配置，防止 `max_tokens` 全耗在推理上返回空正文。
3. **禁止静默吞错（`except Exception: pass`）与错误语义混淆**
   - 涉及状态机、E1 授权、接缝回执、发布门禁与持久化读写一律 **fail-closed**——必须记录结构化日志并显式抛出或暂停激活（历史扫描：`orchestrator/` 曾有 15 处 `except Exception: pass`，其中 `engine.py` 8 处，直接导致 XINTEG 读失败放行）；
   - 网络超时 / 429 / 5xx / JSON 截断一律归为 `NO_VERDICT` 或传输失败（`retryable=true`），**严禁记成内容质量 FAIL 触发返工或用 HTTP 200 包裹业务失败**。
4. **单一事实源，禁止“四处手抄规则”与正则反驳 LLM**
   - 单系统允许的 `inputs`/`states`/`events` 白名单统一调用 `se_contracts.task_owned_contract_symbols` 与 `StateEventsContract`；
   - 回放与真游戏共用唯一规则解释器 `se_contracts/templates/rule_runtime.mjs|.gd`；确定性检查结论优先覆盖模型自述，**禁止再往 `se_contracts/level2_qa.py` 追加中文措辞正则去反驳 LLM**，也禁止写死单个游戏的状态名、推进数值或题材词。
5. **严禁越界先推、巨石继续膨胀与残留未测脏代码**
   - 严格遵守 §4.3 目录归属：改动他人目录或共享层（`se_contracts/`、`se_llm/`）必须走分支/PR 等对应负责人确认后再合入 `new-SE`，**严禁“先推主线再写请负责人复核”**；
   - 严禁继续往巨石单文件（`service.py` 7.6K / `engine.py` 7.3K / `total_merger.py` 3.9K / `frontend/app.js` 6.8K / `deliberation_frontend/app.js` 5.9K）无节制堆砌新功能，新增逻辑优先拆成职责单一的小模块（单函数简洁、无无用导入/死分支）；
   - **严禁带着已知 bug 推送**（反面教材：`af49e2e` 明知 `deliberation/engine.py` 留有无条件 `fixes_applied += 1` 缩进 bug 仍直接推上 `new-SE`，已于 2026-12-24 修复）。
6. **架构拆粒度控制（防止串联概率衰减）**
   - L2 架构拆解小游戏/垂直切片建议控制在 **≤6–8 个任务组**；禁止把简单项目过度切分为 16 组 / 56 任务，避免 LLM 串联直通率指数衰减与 429 雪崩。
7. **过程态与发布不可变锚点解耦**
   - 仅「最终发布树、G2 批准场景清单、必做组集合」绑定强不可变 SHA-256 发布硬门；**严禁**将 `SE_BATCH_LABEL`、临时 `selection_source`、重启时间、非功能性目录刷新等过程态纳入不可变摘要互锁。
8. **测试自包含与密钥零入库**
   - 新增/修改测试必须自包含：涉及引擎插件或模型设置的测试必须显式传参或使用受控夹具/`TemporaryDirectory`，**严禁隐式读取 `.studio_engine_plugins.json`、`.orchestrator/_qa_settings.json` 等 gitignored 文件**；Windows 权限或外部 CLI 缺失时显式 `skipTest`；
   - 配置中只允许写 `api_key_env` 变量名，**严禁**在源码、YAML、JSON、测试、日志、报告与提交说明中写入或打印明文密钥；
   - 所有报告统一入 `docs/reports/`，真 API `RELEASED` 成品统一入 `release/<html5|godot>/`（禁放 Mock），人类全景文档统一入 `herme/`；根目录禁止散落文件。

### 4.8 使用 AI Agent 开发的高频失误根因与防复发规范

> 2026-12-24 暗疾体检复盘：本仓库许多重复且隐蔽的 bug 并非业务本身多复杂，而是**多人并行用 AI Agent 局部迭代**时反复踩中同一类工程陷阱。以下把根因与硬性动作写死，**人和 AI 每次开工前、提交前均须对照**。

#### 4.8.1 五大高频根因（为什么用 Agent 越改越多暗疾）

1. **跨会话失忆 & 照抄过期上下文**：Agent 不知道某模型已停用/下线，直接从旧文档或旧测试里把 `qwen3.7-plus`、`deepseek-v4-pro`、`qwen3-coder-flash`、`kimi-k2.7-code`、`deepseek-v4.1-flash-1214` 原样搬进 `se_contracts/model_pool.py` 与 `orchestrator_runtime.yaml`，甚至写进 `tests/test_roster_defaults.py` 当“黄金标准”锁死。
2. **局部最优与“零冲突并存”补丁癖**：Agent 遇到冲突或不熟悉既有实现时，倾向“另起一套字段/模块/路由”来规避改动风险，结果长出两套平行 CCR、8 处 `seam_acceptance_contract` / `acceptance_contract` 双键，以及 3 处各自维护的禁用模型名单。
3. **用静默兜底换“表面绿灯”**：为了让测试或流程“先跑下去”，Agent 习惯写 `except Exception: pass`、拒收失败退回 `ack_incoming`（静默吞掉非法 L3 消息）、用中文正则反驳 LLM、以及改了注释却没改值（如 `tools/run_fullchain_godot.py` 注释写 180s、代码仍写 `timeout_sec: 600`）。
4. **Mock 自证与未测先推**：单测只验证完美桩和本机 gitignored 状态，不跑真网关/`--dry-config`/契约级回放；改动后不复核 `git diff`，甚至带着明显缩进 bug（如 `fixes_applied += 1`）就推上主线。
5. **巨石文件上反复局部追加**：`service.py`（7.9K）、`engine.py`（7.6K）、`total_merger.py`（4.1K）远超 Agent 单次上下文舒适区，局部补丁看不见全貌，导致常量分裂、死代码沉积、小游戏被拆成 16 组 56 任务。

#### 4.8.2 开工前 & 提交前硬性清单（防复发）

- **先搜后建（Search Before Create）**：新增 DTO、路由、常量、黑名单、配置字段前，先全仓搜索同义实现；已有事实源必须复用或收敛，禁止再造平行副本（如禁用模型只改 `se_contracts.model_pool.BANNED_MODELS`）。
- **默认表与测试禁锁禁用/过期模型**：凡涉及模型默认表、YAML 或脚本，提交前对照 `BANNED_MODELS` 与网关 `/models` 清单；单测必须加“不包含禁用模型”断言，禁止把历史快照模型名当永久真理。
- **失败必须显式可见（Fail-Closed）**：除明确无副作用的可选清理外，禁止 `except Exception: pass`；涉及拒收、授权、回执、持久化的异常必须 `logger.warning/error` 并返回失败/阻塞状态，绝不能退回 `ack` 或返回成功。
- **注释、常量、测试同源复核**：改配置上限/超时/路由时，必须顺带核对相邻注释与 `git diff`；对 `run_fullchain_godot.py` 改动必须附跑 `python tools/run_fullchain_godot.py dry-config`。
- **给 Agent 下任务必附三要素**：① 允许改动的目录/文件边界；② “禁改门禁/禁新造平行机制/禁静默兜底”；③ 明确要跑的定向 L0 + 差异自查命令（不满足不得宣称完成）。

- **跨层调用先查定义再写**：任何路由/方法名必须先用 `rg` 读真实定义并跑至少一条真实调用路径或定向测试，禁止凭记忆；跨层 HTTP 路由以下划线为准（`POST /execution/autorun_wave` 不是 `autorun-wave`），委托回执结算方法是 `receive_e8_package`（不是 `receive_execution_delivery`）；结算/派发结果中的错误必须经 UI `settled.errors` 弹窗可见，禁止 `try/except` 吞掉。
- **长会话强制交接**：见 §4.8.4；不得以无限堆积对话上下文代替把实证结论落盘本文件与台账。

#### 4.8.3 历史技术债偿还状态（2026-12-24 已核销 vs 分期）

**已在本轮核销（附定向回归单测 `tests/test_tech_debt_hardening.py`）**：

- **统一「模型池认领角色」契约收口**：明确 `se_contracts/model_pool.py` 为契约层（`BANNED_MODELS`、模式校验、缺槽默认回退）、`model_library.py` 为认领层（`ModelPoolStore.export_role_claims()` / `resolve_all_layer_routing()`）；`filter_auto_discovered_entries()` 与 `resolve_all_layer_routing()` 强制拦截 `BANNED_MODELS`（即使关闭贵模型过滤或手工 override 也自动忽略并告警）。
- **`orchestrator/engine.py` 双键收口**：全部 3 处 `state["seam_acceptance_contract"] = ...` 双写已移除，统一写 `state["acceptance_contract"]` 并经 `_get_acceptance_contract_raw()` 单口读取（兼容老状态文件只读回退）。
- **配置命令 `shell=True` 收口**：新增 `se_contracts/process_runner.py`（`run_configured_command`），无 shell 控制符的命令一律分词 + `shutil.which` 解析并走 `shell=False`；仅在含 `&&`/`||`/`|` 等显式运算符时告警回退 `shell=True`。已接入 `integration_workspace.py` 与 `scenario_runner.py` 全部 3 处调用点。
- **L2 QA 证据预算自动分片**：`se_contracts/level2_qa.py` 在多文件关键摘录超预算时自动按 `_plan_evidence_shards`（≤4 片）独立预检与分片审阅，经 `_merge_sharded_reports` 保守汇总（任一片 FAIL 即 FAIL）；仅单文件自身超硬上限或超分片上限时才报 `ERR_L2_QA_EVIDENCE_INCOMPLETE`（`NO_VERDICT`）。
- **模型池认领导出 CLI 与全链脚本接入（Batch 1）**：新增 `tools/export_model_claims.py`（导出脱敏 `model-claims/v1` 快照，支持 `--settings`/`--no-discover`/`-o`）；`tools/run_fullchain_godot.py` 新增可选 `--model-claims` / `SE_MODEL_CLAIMS_FILE` 读取统一认领表并剥离 `auto/` 前缀、统一经 `_check_model()` 拦禁用/过期模型，同时保持 `dry-config` 零产品代码 import（附 `tests/test_model_claims_cli.py`）。
- **遗留 `xiyou` 正则模块隔离（Batch 2）**：将 `se_contracts/level2_qa.py` 中 `_SYS_*_RE` 与 `_refute_sys_contract_claim` 整体提取至独立模块 `se_contracts/_legacy_sys_rebuttal.py`（零反向导入，`level2_qa.py` 净减 324 行，规则摘要哈希完全不变；附 `tests/test_legacy_sys_rebuttal_isolation.py`）。
- **产品通用性清理（2026-12-26）**：`se_llm/http_client.py` 收敛为多厂商 HTTP 单一事实源（`normalize_http_provider`、`default_api_base_for_provider`、`build_messages_http_request`、`normalize_llm_response_to_choices`、`extract_llm_reasoning_length`），全面打通原生 Google Gemini REST（`:generateContent`）、Anthropic Messages（`/v1/messages`）与本地 `ollama`/`lmstudio` 在 `se_contracts/level2_qa.py`、`se_contracts/scenario_runner.py`、`execution_plane/ai.py`、`orchestrator/verifier/qa_client.py` 与 `orchestrator/architect_registry.py` 的调用与密钥解析；`model_library.py` 改为通用产品默认（`allow_cli=True`、`exclude_expensive=False`、`allow_non_magpie=True`，保留 opt-in 成本过滤与全局 `BANNED_MODELS` 强拦截），清空测试期 `UNAVAILABLE_MAGPIE_MODELS`（如 `auto/subq-savant-1.4-free`）与 `GATEWAY_SKIP_PATTERNS`，修复 HTTP `provider="gemini"` 误判为 CLI 的问题；新增 `tests/test_product_universality.py`（17 项）。
- **Batch 3（L3 巨石零行为改动拆分，2026-12-26）**：`execution_plane/service.py`（7,947→1,009 行，拆为 `_service_{prompts,helpers,state,remote,total,dispatch,review,produce}.py` 8 个领域模块，全量重导出 197 符号与 153 方法）与 `execution_plane/total_merger.py`（4,079→639 行，拆为 `_merger_{helpers,git,verify,qa_final}.py` 4 个领域模块，全量重导出 145 符号与 75 方法）；所有可 monkeypatch 依赖经 `_svc()` / `_tm()` 动态解析，零跨层导入，零测试修改。
- **Batch 4（L2 巨石零行为改动拆分，2026-12-26）**：`orchestrator/engine.py`（7,679→941 行，拆为 `_engine_{helpers,architecture,gates,dispatch,ccr,projection,reception}.py` 7 个领域模块，全量重导出 157 符号与 124 方法）与 `orchestrator/descoping.py`（2,516→155 行，拆为 `_descoping_{state,simulation,proposals}.py` 3 个领域模块）；动态解析经 `_eng()` / `_descoping_mod()`，零跨层导入；同步修复 `orchestrator/_engine_dispatch.py` 中 `_activate_xintegr_locked` 未限定 `executable_xinteg_enabled` 导致 `test_r02_vertical_slice` 误放行的既有回归（`c7f0b46` 引入）。
- **静默吞错清理**：全仓 prod `except ...: pass` 从 89 处降至 64 处（`orchestrator/engine.py` 8→0、`studio/server.py` 9→1、`execution_plane/service.py` 7→3），剩余主要为 `unlink`/`close`/`chmod`/`rfile.read`/SQLite 幂等 DDL 等无副作用清理。
- **全量 L0 门禁基线（2026-12-26）**：`python tools/test_gate.py full --jobs 8` **141/141 PASS / 1,383 ran / 14 skipped / 0 failures / 0 errors / 277.37s**；`ui_truth_frontend_ok`、`arch_viz_frontend_ok (641 checks)`、`dry-config` 全绿。

**仍需分期偿还（低优先级后续清理）**：

- **L1 HTTP 适配统一**：将 `deliberation/adapters/api_adapter.py` 自建 Google/Anthropic 请求构造改为复用 `se_llm/http_client.py`；
- **遗留退役清理**：待旧 `xiyou` 项目彻底下线后整文件移除 `se_contracts/_legacy_sys_rebuttal.py` 及 `scenario_runner.py`/`integ_runtime.py`/`context.py` 遗留题材词。

#### 4.8.4 长会话幻觉与交接规范（2026-12-29 新增，强制）

- **实例**：Orca/Antigravity Gemini 会话 `1af3fbd5-9341-483f-af07-0986187514be`（标题 `Continue Orca session work`，工作区 `D:/software-engineering`，2,600+ 步 / 53MB）续接自 2,708 步的 `59244b3a-df16-4082-bf24-f946526087ac`；累计 5,300+ 步后出现自相矛盾、接口/方法名凭记忆写错（`/autorun-wave`、`receive_execution_delivery`）、事实漂移与重复报错已完成项。
- **规则**：① 单个 AI 会话达到一个里程碑或上下文接近模型窗口/明显变慢时，必须先交接再新开，不得无限续接；② 交接必须把已实证现状、未决/在研项、基线 commit、验证证据与下一步写入本文件 §3 及 `docs/12_28_live_playtest_backlog.md`（或对应台账）；③ 长会话里的任何结论（代码/测试/接口/状态）写入规范或提交前，必须用源码、测试或接口实查复核，**不以对话记忆作为事实源**；④ 新会话开工先读本文件与台账，不把旧会话措辞当需求；⑤ 出现「凭记忆写错接口/状态」立即登记本清单并补回归测试。

## 5. 模型与计费

- 真实运行用阿里云百炼兼容接口的真实 API。计费顺序：模型免费额度先扣，
扣完走按量付费，学生代金券抵扣按量费用——**免费额度耗尽的模型可继续用**，
不必停用（2026-12-20 查账单坐实：券持续抵扣百炼费用）。
- **停用 `qwen3.7-plus`**：该模型有 20% 优惠与代金券互斥，券抵为 0，
产生需现金支付的应付，现金余额为 0 时触发欠费停服。同系列模型若出现
同类现金应付报错，立即停用并留痕。
- 模型额度耗尽/限流时，立即换同档或更强替代模型并留痕（哪个换哪个、原因），
不要卡住等、不要降级到弱模型空转。强模型优先用于升级档、审校与 QA，
以收敛速度为准，不必省 token。
- 执行层 roster 在执行服务配置中维护（11 角色）；换模型后确认
执行/审校跨家族，避免同模型自审。

## 6. 怎么跑

依赖：`requirements.txt`（pydantic、PyYAML、websocket-client）。

```bash
# 一键联调：L3 执行服务 (8081) + L1/L2 Studio 门户 (8080)
python run_all.py --mock --demo-seed --studio-port 8080 --execution-port 8081

# 分层独立启动
python deliberation_app.py --mock --port 8765 # L1 讨论层
python app.py --mock --port 8000 # L2 编排层
python execution_app.py --execution-template examples/execution/xiyou_v2_full.yaml --port 8081 # L3 执行层
python studio_app.py --mock --demo-seed --execution-url http://127.0.0.1:8081 --port 8080 # L1+L2 门户
```

- `--mock` 为离线仿真（零 API Key）；真实运行去掉 `--mock` 并经环境变量注入密钥，
各层模型配置见 README「模型配置彻底分层」一节。
- 测试：`python -m unittest discover -s tests -v`（全量）；
全量门禁对照：`python tools/test_gate.py full --jobs 8`；
前端契约与拓扑断言：`node tests/ui_truth_frontend.test.mjs`、`node tests/test_arch_viz_frontend.mjs`；
定向示例：`python -m unittest tests.test_single_chain_release_e2e tests.test_l310_budget_and_roster -v`。
- 真跑全链路：L1 冻结 handoff → L2 建图派单（首次派发先走 G2 场景审批）→
L3 按组生产合流 → 联调组 → declare_complete → QA-FINAL（真实入口）→
发布硬门 → RELEASED。发布合同配置见 `docs/l3_release_hard_gate.md`
（`total_release_contracts` 由运营审批配置，API 请求体不可覆盖）。
- Godot 本机验证：用 Godot 4.7.x 无头导入并运行主场景
（`godot --headless --import` 后运行主场景，观察终局状态）；
导入前删除工程内 `.godot/` 缓存目录，避免跨平台缓存假报错。
发布入口门实现见 `execution_plane/godot_release_entry.py`，
HTML 入口门见 `execution_plane/html_release_entry.py`。

## 7. 已知坑

- **SYS 声明式表达力**：系统声明（transitions）表达不了按压时长等连续量时，
场景作者容易发明需求外数值、生产者猜常量、L2 QA 按真实标准打回，
三方口径不一致是 TG-M05 长时间不收敛的根源。对策是数值单一事实源约定
（基线/惩罚/推进公式/mode 分支写进三方提示词）；数值接地校验尚未做。
- **场景审批是新人工关口**：自动化脚本不适配 G2 `approve_scenarios`
会被 `scenario_approval_required` 拦住派发，续跑脚本先适配再跑。
- **单链证明用模型桩**：`test_single_chain_release_e2e` 的模型层是确定性桩，
只证明管线配合，不证明真模型收敛；且该测试写死要求真实 Edge，
无 Edge 的机器上会跳过/报错（Windows+Edge 上跑通）。
- **npm 回放 stdout 污染**：`npm run replay` 的 banner 会污染 JSON 输出，
回放/构建命令须带 `--silent`（或注入 `npm_config_loglevel=silent`）。
- **浏览器门前置条件**：HTML 真实入口验收需要本机 Chrome/Chromium/Edge
（运营配置 `browser_executable` 指定路径）与 `websocket-client`；
root 环境跑 Chrome 需 `--no-sandbox`。配置/浏览器缺失会阻止正式发布，
这是设计行为，不要绕过。
- **Godot 独立回放协议**：Godot 实际 CLI 构建与冒烟能执行，
但独立回放因 stdout 未满足单一 JSON 对象协议被拒绝；
Godot 正式发布限制继续生效，真实入口证据齐备前只出内部构建。
- **引擎生成件归属**：Godot 生成的 `.godot/`、`.import`、`.uid` 等文件
在合流归因时须按生成件处理，否则发布证据校验会报无归因候选变更。
- **预算预留与重试计费**：L3-10 已落地非计费重试统计（429/超时/连接错误不扣 `calls_used`）、
`served_model` 真实模型记录与在途换模型锁（`tests/test_l310_budget_and_roster.py`）；
但真实付费 API 并发压测下的预算预留释放仍待实机联调验证，调预算前先核对 `non_billable_calls` 与预留口径。

## 8. 待人类裁决的核心问题（2026-12-21 合并后；AI 禁止自行修复）

> 以下问题已由本轮真实 API 测试（基线 `8814cdf`，结果 RELEASED，报告 `docs/reports/12_21_API测试报告_8814cdf.md`）
> 与合并远端 `9138385/ff59155/81f57ba` 后的全量虚拟门禁实证。负责人明确要求：**不要由 AI 自行修改代码/测试/契约来“修绿”或绕过，交人类决策后再立项**。

### 8.1 P0 合并后虚拟门禁 1 红：缺回执补发链与旧测试口径冲突，且存在无回执交付死锁

> **状态（2026-12-23，人类已裁决选项 1 并修复，待全量门禁与真实 API 真跑）**：缺回执交付收到
> `resend_request` 时清 `v6_delivered_emitted_for` 并以 `receipt_resend_requested_at` 为门重铸
> `merge_audit_receipt`（复用 manifest 漂移重铸参数组装，铸后复验；首次发出/reconcile 不触发）；
> 重铸失败回报 `delegation.receipt_status="remint_failed"`，L2 改判非可重试新码
> `DELEGATED_RECEIPT_REMINT_FAILED`（不带 retryable/resend_request），走现有返工分支可重派新 E1。
> 首次铸造失败跳过的本地目标分支更新在重铸成功时补齐（仅创建/快进，分叉报错）。
> 测试改新语义并新增重铸失败重派用例。

- 当前 `new-SE@81f57ba` 全量门禁：**119 模块 / 118 通过 / 1 失败**（1148 ran / 12 skipped / 1 failure / 0 errors，383.14s）。
  失败：`tests/test_new_se_execution_contract.py:138` `TestNewSEExecutionContract.test_merged_delivery_without_receipt_can_be_redispatched`，
  断言 `self.eng.dispatch_ready_groups(PROJECT)["dispatched_groups"] == [BOOT]`，实际 `[]`（期望 `['TG-BOOTSTRAP-TECH']`）。
- 归因（临时 worktree 只读复现，主工作树两处本地修改与此无关）：
  - `81f57ba` 在 `orchestrator/engine.py:153-159` 把 `DELEGATED_RECEIPT_REQUIRED` 加入 `RETRYABLE_E8_FAILURE_CODES`，
    并在 `:6488-6502` 给拒收回执设置 `retryable=True` 与 `resend_request`；`:6655-6661` 进入可重试分支后不设置 `rework_task_ids`，
    任务停在 `WAITING_VERIFY` 而非 `FAILED`，`e1_planner.py:388-404` 的 `group_is_ready` 返回 False，故不再重派新 E1。
  - 该测试断言的是旧语义（缺回执 → 返工并重派新 E1）；但实现同时存在真实死锁：用例故意让 L3 生成 `merge_audit_receipt` 时抛 `ValueError`，
    L3 交付中根本没有 `merge_audit_receipt`，`execution_plane/service.py:2407-2418` 的补发分支却要求 `delivery.get("merge_audit_receipt")` 为真才补发，
    `_emit_v6_delivered`（`:4246-4290`）也只重签“已有但 manifest 不一致”的回执；结果 L2 不重派、L3 不补发，该组永久卡在 `TECH_REJECTED`。
  - 对照：`8814cdf` + `9138385` 的 `Sequence` 修复上该用例 PASS。
- 人类需决策（AI 不实施）：
  1. 补恢复路径：允许“`MILESTONE_ACTIVE` 但缺回执”的交付在收到 `resend_request` 时清标记并重铸回执；重铸失败要回报 L2 使其可重派新 E1；
     同步把 `tests/test_new_se_execution_contract.py:134-141` 更新为新语义（可重试+`resend_request`，补发带回执后接收通过）。
  2. 或明确采用“缺回执只补发、永不重派”，仅改测试断言 `dispatch=[]`，但须接受无回执交付无法自愈的风险。
  3. 或回退/收敛 `81f57ba` 中 `DELEGATED_RECEIPT_REQUIRED` 的 retryable 语义与测试口径后再评估。
- 本轮证据：`.team/1221_full_gate_after_pull.log`、`.team/1221_target_new_se_exec_contract.log`（本地未跟踪）。

### 8.2 P0 A0a-B2 接缝治理在 G2 真实主线 fail-open

> **状态（2026-12-22，已修复并整合远端 665a5a5，待真实 API 真跑）**：已按 `docs/12_22_verification_rule_semantics_repair_spec.md` T5 修复——
> `engine.py::_approve_scenarios` 重发布时恢复 `seam_contract`/`seam_checkpoints`/`trusted_seam_runner_digests`
> （旧计划 basis / 已编译 `seam_acceptance_contract` / v3 重新编译，无接缝项目零注入）；`server.py::_build_total_merger`
> 注入真实 `seam_build_smoke_runner`（复用 `WorkspaceManager.run_build_and_smoke`，缺命令/异常 FAIL 不静默）。
> 新增 `tests/test_g2_seam_republish.py`（3 项）验证 G2 重发布字段保留与 `total_seam_receipts` 非空。
> **验证边界**：单元/夹具证据（build smoke 用 stub 或本地 node 命令），非真实 API；旧已 RELEASED 现场未重启，仍须新 spec/新 runtime root 专项真跑。

- 冻结 `acceptance_basis/v3` 没有 `seam_contract` / `seam_checkpoints` / `trusted_seam_runner_digests`，L3 `total_seam_receipts=0`，整链未触发任何 `SEAM.*` 检查。
- 根因：初始计划 `orchestrator/engine.py:947-958` 写入了接缝字段，但 G2 `approve_scenarios` 重发布（`:3387-3404`）未传入，
  `se_contracts/release_plan.py::publish_plan` 只写传参；`execution_plane/server.py:442-455` 构造 `TotalMerger` 也未传 `seam_build_smoke_runner`；
  `tests/test_a0a_seam_governance.py` 直接调 `publish_plan`，没有覆盖 G2 整链。
- 人类需决策：是否修复 G2 重发布保留接缝字段并注入 build-smoke runner；修复后 `XINTEG-STATIC-01`/`SEAM.*` 会真正启用，
  需要新 spec/新 runtime root 专项真跑，预期会新增硬约束与返工，不能在现有已 RELEASED 现场直接打开。

### 8.3 P0 真实入口契约（real-entry/v1）的状态机没有进入需求/验收单一事实源

> **状态（2026-12-22，已修复并整合远端 665a5a5，待真实 API 真跑）**：已按 T3 落地——`entry_contract.py` 明确 `ENTRY_STATES` 精确 5 值/禁止 `:后缀`
> （`is_legal_entry_state(..., allow_suffix=False)` 严格口径），业务阶段另写 `data-game-phase`/`se_phase`；
> INTEG 验收 AC3 与 `integ_runtime.py` 生产者/审校提示词、静态门纳入 real-entry/v1；`check_html_entry_contract`/`check_godot_entry_contract`
> 增加严格状态值与轻量反作弊（点击处理无逻辑直接硬写终局、Godot `se_drive` 仅翻状态）开关（缺省向后兼容）；
> `static_violations` 对带文本候选执行入口预检（联调/总合流前置）；L2 QA 契约门经同一 `static_violations` 暴露违规。
> 新增 `tests/test_rule_semantics_repair.py` 严格入口/反作弊用例。**验证边界**：静态检查与夹具，无真实 Edge/Godot 新真跑；
> `check_*_entry_contract` 仍只证明契约面存在与词表合法，不证明玩法真实。

- `se_contracts/entry_contract.py` 定义了发布门状态机，但 handoff/L1 需求没有定义胜负终局条件；
  `context.py` 给 INTEG-RUNTIME 的验收 AC 只有 AC1–AC3，没有入口契约项；
  `check_html_entry_contract` 只在 `execution_plane/html_release_entry.py` 与当前 fail-open 的 `seam_runner.py` 调用，
  `integ_runtime.py` / `service.py` 筛选、`level2_qa.py`、总合流均不预检；`is_legal_entry_state` 允许 `:后缀` 与 `default_html_cases()`
  精确断言 `before="playing"` / `after="won"` 冲突。
- 本轮实证：INTEG v3 一路合入直到 QA-FINAL 才报缺 `won/lost`；v4 因 `playing:day1` 被浏览器前置断言拒；
  最终 v6 由 `main.js playSession()` 单次点击跑完脚本化一局、`renderer.deriveGameStatus` 以 `curse>=3` 等启发式判终局才通过；
  L2 QA 已将终局判定策略/第 7 日出口留白列为非阻断观察。
- 人类需决策：补 L1/验收契约的终局语义表达位、把入口契约纳入 INTEG 验收项并前移确定性预检、统一后缀/精确匹配口径；
  `entry_contract.py::html_entry_contract_prompt()` 已有一句“禁止把 day/night 写入 data-game-state、首次渲染保持 playing”的提示词消歧（本轮已提交），但不解决上述结构缺口。

### 8.4 P0 SYS 声明式运行时语义缺少共享解释器

> **状态（2026-12-22，已修复并整合远端 665a5a5，待真实 API 真跑）**：已按 T1/T2 抽出共享规则运行时 `se_contracts/templates/rule_runtime.mjs`
> （`createRuntime/applyTransitions/canonInput/toComparableNumber/whenStateConditionMatches`，`when_state` 全算子
> `eq/ne/lt/lte/gt/gte/in`、`set_state` 增量与 clamp、`frame_policy`、save/load、`eval_mode` 缺省 sequential / `staged` 两阶段：
> 阶段 1 `on_input` 规则基于动作前快照，阶段 2 `phase:"post"`/无触发阈值终局规则基于更新后状态）；
> `scenario_replay.mjs` 改为薄包装静态导入它；`scenario_runner.py`、`plugins/engines/{html5-web,godot4-2d}/plugin.py`、
> `harness_bootstrap.py` 落盘 `game/tools/rule_runtime.mjs|.gd` 与 `game/src/platform/rule_runtime.mjs`；
> Python 回放器 `scenario_runner.py` 支持 staged；`integ_runtime.py` 提示词/AC/静态门要求 import/preload 共享运行时，
> 禁止手写 `when_state` 算子匹配器（纯装配/旧夹具不误报）；回放夹具新增 3 条 staged 用例；SYS 级联阶梯预检对 staged 系统不误报。
> 新增 `tests/test_rule_semantics_repair.py`（共享运行时算子/staged/clamp/frame_policy、Node↔Python 一致性、静态门）。
> **验证边界**：Python+Node 夹具已跑；**本机无 Godot 4 CLI，Godot 回放运行用例仍 skipped**（模板静态断言通过）。

- SYS `transitions`（`when_state` 算子 `{lt:3}`、规则声明顺序/同动作级联、`frame_policy`、内部记忆键）在回放侧
  （`se_contracts/scenario_runner.py` / `templates/scenario_replay.mjs` 等）与 INTEG 生成的 `game/src/modules/gdd-m01/runtime_core.js` 两套实现。
- 本轮实证：INTEG v5 的 `transitionMatchesState` 用严格相等，真实游戏运行时 `IN_CONCEAL_DISGUISE` 的 `{"lt":3}` 增量规则永不触发，
  而 9 个批准场景回放全过；L2 QA 在真实入口通过后才发现。SYS-001 的“+1→阈值溢出”同动作级联也仍靠提示词+回放兜底，
  glm-5.4 连续两版写反规则顺序；新 HEAD 收敛硬闸随后挂起。
- 人类需决策：抽出跨层共享 JS 运行时/生成绑定，让回放、INTEG 游戏运行时、L2 确定性门使用同一语义实现，并补场景驱动真实运行时的检查
  （涉及 `scenario_runner.py`、`templates/`、`context.py`、`integ_runtime.py`、`level1.py`、`level2_qa.py`、`total_verify.py`）。

### 8.5 P1 R-03 局部修复缺少“失败检查 → 文件/范围”结构化定位契约

> **状态（2026-12-22，已修复并整合远端 665a5a5，待真实 API 真跑）**：已按 T4 落地——`acceptance_contract.py` 新增可注册匹配器表
> `register_check_matcher/list_check_matchers`（内置规则按优先序注册，外部 regex/callable 可追加）；
> 编译条款带 `verdict_owner`（deterministic：确定性 check/批准回放/TARGET 数值范围；qa_rubric：uncompiled/纯语义），
> 旧契约缺字段时由 `contract_checks.item_verdict_owner` 推断、不改写旧字典；`evaluate_contract_items/apply_contract_strength`
> 仅 deterministic 归属允许确定性覆盖并记 `deterministic_overrides`，qa_rubric 完全交独立 QA；L2 QA 提示词对确定性实测 PASS
> 条款加 `deterministic_verified/qa_marker` 标注，`_refute_sys_contract_claim` 收窄为仅无结构化 verdict 历史兜底。
> 局部修复：`level1.py` SYS 回放失败在 `details.sys_replay.target_files`、`SYS.SCENARIO.REPLAY` evidence 与失败文本写入
> 声明文件相对路径；`repair.py` 优先消费结构化 `target_files`（限定已知写域，未知仍显式 `not_localized`）。
> 新增 `tests/test_rule_semantics_repair.py` 定位/裁决权用例；契约与 L2 QA 回归通过。
> **验证边界**：单元/夹具证据，非真实 API 真跑。

- `execution_plane/repair.py::localize_repair_scope` 只从失败文本用路径子串匹配；`SYS.L1.v1` 场景失败文本无文件路径 → `not_localized`，
  直接升级整份重生成；SYS-001 v1/v2、SYS-002 v1 的修复审计均为 `authorized_files: []`；两次同指纹触发收敛硬闸 `WAITING_DISPOSITION`，
  本轮靠官方 `operator retryround`（`approval_source` 留痕、升级 qwen4-max）解挂。
- 人类需决策：在 `VerifyFinding`/L1 报告/`check_registry.py` 增加结构化失败文件/范围定位，`service.py` 透传、`repair.py` 消费，
  并与收敛硬闸/运营反馈区分“无法修复”和“未能定位”。

### 8.6 P1 模型路由与 roster 独立性

> **状态（2026-12-23，最小集已修复，Studio 异步化延后）**：任务级模型熔断（连续失败阈值 2、
> 冷却 600s 半开试探、切同档替代且禁 qwen3.7-plus/deepseek-v4-pro、事件可观测）与 JSON 解析护栏
> （围栏/废话提取、结构化 `MODEL_JSON_INVALID` 错误）已落地 `execution_plane/ai.py`；
> producer 与 total_qa 同 provider+同 model（规范化去 `auto/` 前缀、mock 占位豁免）保存时硬拦截，
> 现行 fixture 与 `Roster.defaults()` 自检通过。真跑脚本脱敏移 `tools/run_fullchain_godot.py`
> （密钥只认环境变量、Godot 路径认 `SE_GODOT_EXECUTABLE`、生产 qwen3.8-max/QA 与 total_qa qwen4-max），
> 三个引用测试改指 `tools/` 并删 skip 守卫。Studio 启动异步化延后：规划结果改写任务图且
> `load_project` 全程持引擎锁，只提前监听业务仍阻塞，须引擎状态机+前端单独立项。

- 本轮 glm-5.4 对 INTEG 大包两次 300s 超时；qwen4-max 对 SYS-001 首次返回 17k 字非 JSON 文本（重试后成功）；
  为续跑将 system 生产者切到 `auto/qwen4-max`（备份 `.team/1221_roster_glm_before_switch.json`），
  此时 system 生产者与 `total_qa` 同模型，只满足 `total_qa != merge` 与 producer/reviewer 跨家族，独立性弱于上一轮；
  Studio 启动还在 HTTP 监听前同步调用架构规划 LLM（首次 start 90s 超时，约 2.5min 才就绪）。
- 人类需决策：是否增加任务级模型熔断/同档替代与 JSON 解析护栏、把启动架构规划异步化、以及补 producer 与 total_qa 的独立性校验/roster 调整。

## 9. 根因不变量（INV-1~INV-11）与防漂移护栏使用说明（Item44/45 Wave 0）

> 维护要求：修改跨层契约、磨砂/预算上限、返工反馈/收敛、QA-FINAL 证据或引擎脚手架后，
> 必须同步运行本套护栏并更新基线白名单；禁止新增平行实现与裸截断魔数。

- **INV-1 Shift-left parity**：终检会跑的确定性门（build/smoke/replay/real-entry 静态）须在生产/修复期以同一脚本同版本执行。
- **INV-2 作用域唯一事实源**：`smoke_req_ids` 推导/传递/引擎读取只允许一份共享实现，单组不跑未合入模块测试。
- **INV-3 跨层同一契约共用实现**：`run_l2_group_reviews`、`filter_compile_warnings_for_task`、路径归一化不得 L2/L3 各养一份。
- **INV-4 信息流单一权威截断**：按信息流登记 `se_contracts/limits.py`，统一 `clip_head_tail(text, limit, marker)`，禁止新增裸 `[:N]`/`limit=N`。
- **INV-5 跨轮返工约束账本**：返工反馈必须携带「已通过约束」与「本轮新失败」两段，禁止单轮覆写失忆。
- **INV-6 全路径收敛硬闸**：`total_reject`/screening/retryround 统一写 `failure_fingerprints`，检测同指纹与 A↔B 震荡。
- **INV-7 证据不可变历史**：QA-FINAL 报告与 build/smoke 日志 append-only 或唯一命名，禁止覆盖历史。
- **INV-8 人工出口完整证据**：`WAITING_DISPOSITION` 可见完整失败明细/日志，可写 guidance、可回退、可发 CCR，不重复空转。
- **INV-9 写域合并单调性**：上游/骨架返工不得回退更晚合入的下游文件（候选落盘校验基线 sha）。
- **INV-10 授权/重授权单调可自愈**：上游回执变化时下游安全自动续签，上限与返工代次对齐。
- **INV-11 脚手架/测试/提示词/交付规范同源**：replay 测试、`entry_contract` 初始状态、`integ_runtime` 提示词/AC 与 `deliverable_specs` 同一来源。

**护栏使用方法**

1. `se_contracts/limits.py`：新增上限先按信息流命名登记到 `LIMITS`（并加模块常量），调用点用 `get_limit(name)`/`clip_to_flow(text, name, marker)`；
   `se_llm/http_limits.py` 只管 HTTP/SSE 字节预算，二者不可混用。
2. `python -m unittest tests.test_invariants_registry_and_lint tests.test_invariants_parity tests.test_invariants_rework_evidence tests.test_invariants_impact_matrix`
   （或 `tests.test_invariants_*` 全套）：静态白名单/重复实现/前端缓存/可发现性 + 跨层 parity + 返工证据不变量。
3. 新增裸截断会让 AST 白名单测试红灯：先登记限额并用 `clip_head_tail`，不要把新点直接塞进白名单；
   已知违反点被修掉后，从 `BASELINE_AST_TRUNCATION_WHITELIST` / `BASELINE_DUPLICATE_DEFS` 删除对应条目。
4. `expectedFailure` 用例（轨道 A/B/C 本波修复项）在对应修复落地后由合流 worker 摘除装饰器；
   未落地前保留标记，禁止用放宽断言代替摘除。
5. `python tools/check_impact_matrix.py`（默认只告警 exit 0；提交前建议 `--strict`）已接入 `tools/test_gate.py` 的 full/fast/affected 软告警步骤；
   改 `execution_plane/` 非测试文件须同 diff 带 `tests/` 变更或在提交说明写 `IMPACT_EXEMPT: <原因>`；
   改 `se_contracts/level2_qa.py`、`se_contracts/templates/*`、`plugins/engines/*/plugin.py`、`engine_plugins/builtin/*/plugin.py` 须同 diff 命中对应引擎/parity 测试。

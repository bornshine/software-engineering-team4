# 12 月 20 日 L2 / L3 审计联修

工作基线为 `586b1e36c76fc6253cab640a65ec452399ed1652`，与工作区读取到的 `origin/new-SE` 一致。审计基线为 `bff3143`。本轮核对了 `1315be5..586b1e3` 的 13 个远端提交，并以 `bff3143..586b1e3` 的增量复核审计结论。代码与验收都在新 Orca 工作区和隔离测试目录执行。

## 联修结果

| 审计项 | 处理结果 |
| --- | --- |
| L2-1、L2-2、L2-3 | 沿用运行时联调组派发、独立场景新鲜度和异步派发。HTTP 回环测试校验实际 L2 发出的运行时联调任务边。G2 场景改写先写临时目录，重新核对需求版本和交接摘要后才落盘。 |
| L2-4、L3 最终 QA | v2 验收依据绑定逐任务 AC 与产物策略、检查注册表和阈值配置、批准的场景文件、组规则及会话和交接包。L3 用组回执的逐任务 L1/L2 证据摘要复核最终发布；合流、审计回填和发布保留候选 Git 树、共享写入归属和可选组撤除回执。 |
| L2-5、L3-9 | CodeBuddy 在独立补丁处理共享符号守卫和外置引擎路径。 |
| L2-6、L3-4/5 | L2 只接受匹配当前验收依据、Git 树和返工代次的 L3 报告。发布投影验证 L3 发布回执，返工撤回旧投影。L3 消费 L2 的组级停止信号，保留 PAUSE 控制。旧交付与证据留档，改版交付具有新候选和新回执。 |
| L3-1、L3-2、L3-12、L3-13 | 保留真实入口、候选 Git 身份及既有发布限制。CodeBuddy 补测历史空候选提交。 |
| L3-3 | 正式完成要求 L2 权威计划及批准物、运营合同和必需组全量合流。空清单、子集和无计划清单无法缩小正式范围。可选组按合同处理，已有写入的失败可选组需要撤除回执。 |
| L3-6、L3-7 | L2 批准的场景文件用于 L3 的合流、复验、生产修复沙箱和 SYS restore。同一批次固定内容，出现文件缺失或摘要漂移时显式阻断。 |

## 审批与迁移

正式执行项目首次派发请求先准备场景，并返回 `scenario_approval_required`、`manifest_sha256` 和逐文件摘要。审核场景后，在现有 G2 决策入口提交 `action: approve_scenarios`、`manifest_sha256` 和 `actor`。L2 复验实际冻结的字节，创建新发布计划版本。随后可从执行概览的 `plan.published_plan` 读取计划摘要，供运营合同绑定真实入口断言。派发后改变需求或验收内容须走新的规格版本，再显式批准并重新验收。历史计划和报告仍可诊断及查询。

L3-8 已有隔离死信、受控重放和本次同步 `degraded` / HTTP 422。后续可单独增加积压状态和重放审计 ID，避免改变旧消费者对单次同步状态的解释。L3-10 仍需确定失败类别计费、重试预算及 roster 版本的审批和恢复语义，最小改动是在现有授权记账里增加已审批版本和失败分类，保留原账本兼容读取。L3-11 已有进程内 HTTP 202 作业和查询，失败与无操作有不同代码。跨重启持久化时应保留现有响应形状，并为已完成、重放和未找到的旧作业明确保留期。上述横切 API 与预算策略本轮沿用基线。

## 验证

- 默认 `execution` owner 的回环测试使用 L2 真实 G2 审批及 E1 HTTP 派发。L3 合流后返回委托审计回执，L2 实际接收。打回后重复生产、合流、交付和接收，验证新包与候选提交，并保留旧记录。该回环使用确定性场景作者和生产替身。
- 独立 HTML 小项目测试实际创建候选工作树、跑 L1 和本地构建冒烟、快进 Git、从浏览器点击真实入口观察 `playing → won`，执行打回、拒绝旧包、合入新版本、重跑终检并在隔离仓写实际标签。随后用实际 L3 报告和发布回执验证 L2 的 `AWAITING_RELEASE → RELEASED` 与重复投影。此测试替换组级和最终 QA 的模型响应，构建冒烟使用本地测试命令。上述两条测试曾分别覆盖回环与独立收尾；单次串联回归见下条。
- 单次串联回归 `tests/test_single_chain_release_e2e.py::TestSingleChainRelease::test_execution_owner_single_project_release_chain` 在同一个默认 `execution` owner 的 HTML 隔离项目、同一份冻结验收依据和同一条执行过程中，从 G2 `approve_scenarios` 与真实 HTTP E1 派发开始：BOOTSTRAP 首轮交付后在激活前 `reject_total` 打回，重投新包与新候选提交并由 L2 重新收件；随后必需组 `TG-BOOTSTRAP-TECH`、`TG-GDD-M01`、`TG-GDD-M02`、`TG-INTEG-RUNTIME` 全部以 real 证据合流，执行真实 Node 构建/冒烟和真实 Edge 入口点击（`playing → won`）终检，在隔离仓真实快进并创建 `release/v1.0.0` 标签，最后验证 L2 的 `AWAITING_RELEASE → RELEASED` 投影与重复同步幂等。模型层明确使用确定性本地桩（场景作者、生产/审校/分派/合流/总 QA 模型响应），L1、构建冒烟、Edge 入口、HTTP 派发/回执、Git 合流/标签与状态投影均未打桩；不宣称付费真实模型或外部网络 E2E。
- 定向覆盖旧计划、空与子集清单、synthetic / 过时交接、注册表配置漂移、候选树污染、旧代次、共享写入、可选撤除及审计回填。
- 阻断外部网络的四路全量发现为 910 项，初轮有 24 项失败或错误、12 项跳过。43 项联修定向、42 项场景/恢复/返工兼容定向通过，最终版本的 10 项发布与控制定向通过，新增 HTTP 回环返工也单独通过。干净 `586b1e3` 的 20 项选择性复测复现全量失败中的 18 项，另外 3 项缺少工作区外的 Godot 运行脚本或真实模型配置。Godot 实际 CLI 构建与冒烟能执行，独立回放因为标准输出未满足单一 JSON 对象协议被拒绝。Godot 的正式发布限制继续生效。

## 最终整合复验（CodeBuddy）

- 整合内容：`586b1e3` + Codex `ee7bd28` + 独立补丁（L2-5 共享符号守卫与中文紧邻回归、L3-9 外置 html5-web/godot4-2d 骨架归一化与 Git 树冲突拒绝、历史空候选回执回归）+ `tests/test_single_chain_release_e2e.py` 单次串联回归。
- 整合修复：`orchestrator/engine.py::receive_e8_package` 的同包已接受快速返回增加条件：仅当新回执也为 `TECH_ACCEPTED` 且 `integration_base` 与旧回执一致时复用旧回执；避免 HEAD 漂移后返回陈旧回执，导致 `activate_milestone` 继续报 `BASE_CHANGED`。`tests.test_orchestrator_execution_bridge.TestOrchestratorExecutionBridge.test_2_formal_e8_real_build_smoke_and_base_drift_guard` 恢复通过。
- 单次串联回归：`python -m unittest tests.test_single_chain_release_e2e -v` → 1 test OK。范围与断言见上节；模型层为本地确定性桩，未替换 Edge、Git、HTTP 与状态投影。
- 全量对照命令：`python tools/test_gate.py full --jobs 8`。干净 `586b1e3`：89 模块 / 907 项 / 12 skipped / 10 failures / 12 errors，失败模块 14 个（`test_autorun_chain`、`test_context_slimming`、`test_engine_plugins_godot_html`、`test_execution_ai`、`test_execution_remote`、`test_fix412_g1`、`test_fix412_g2`、`test_fixer_core_fixes`、`test_godot_fullchain_receive_path`、`test_integrated_features`、`test_l3_release_hard_gate`、`test_model_pool`、`test_new_se_execution_contract`、`test_total_merger`）。最终候选树：90 模块 / 913 项 / 12 skipped / 10 failures / 12 errors，失败模块 13 个（同上但不再包含 `test_l3_release_hard_gate`）。候选树失败/错误测试集合是基线的真子集，**无新增红灯**；基线的 `test_real_html_qa_binds_history_and_checks_before_tag` 已被 `ee7bd28` 修复。`test_http_route_exposes_chain_and_replays` 的 `WinError 145` 临时目录清理错误在干净基线单跑同样可复现，且该测试本身在基线已因 `202 != 200` 失败，属既有失败测试的清理抖动。

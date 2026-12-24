# L2 待验证问题执行报告（2026-12-24）

- 执行：DSH 验证代理（只读验证与测试取证，未修改任何产品源码、断言、契约或配置）
- 基线：`new-SE` @ `e613c1be37d3f3699361e3e794ca2b85ddf0de19`；验证期间 `git status` 仅原有未跟踪项（`.team/`、`汇报材料/`、`docs/SE架构优化建议评估报告_20261220.md`），本报告新增为未跟踪文件
- 验证档位：L0 全量门禁 + 前端静态/断言检查 + 未完成项代码核对 + 真实 API 的 L1 尝试（隔离运行目录）
- 日志目录：`.team/l2_run_20261224/`（本地证据，不提交）

## 一、L0 全量门禁

命令（后台）：`python tools/test_gate.py full --jobs 8`，日志 `.team/l2_run_20261224/full_gate.log`（PowerShell 重定向为 UTF-16；UTF-8 片段见同目录 `full_gate.utf8.log`）。运行区间 11:03:09–11:12:00。

| 指标 | 结果 |
|---|---|
| 模块 | 132 total，130 passed，2 failed |
| 用例 | 1289 ran，16 skipped，1 failure，1 error |

- **L2 相关模块全部通过**，包括：`test_acceptance_contract_v3`、`test_contract_execution`、`test_g2_seam_republish`、`test_a0a_seam_governance`、`test_a0b_replay_and_cr_v2`、`test_a1_asset_delta_and_matrix`、`test_a2_localizer_migration_ui`、`test_stage_b_ccr_governor`、`test_ccr_general_adjudication`、`test_ccr_boundary_flows`、`test_migration_contract_chain`、`test_projection_recovery`、`test_incidental_ccr_security`、`test_l2_qa_contract_gate`、`test_l2_qa_format_repair`、`test_qa_grounding`、`test_optimization_1222`、`test_finish_dispatch_rework`、`test_v6_architecture`、`test_l22_async_dispatch`、`test_l23_scenario_policy`、`test_l26_rework_convergence`、`test_contract_symbol_single_source`、`test_v67_l2_l3_joint_virtual`、`test_orchestrator_bug_audit_fixes`、`test_new_se_execution_contract`、`test_transport_and_gate_limits`、`test_single_chain_release_e2e`、`test_l3_release_hard_gate`、`test_viz_topology` 等。
- 前轮 5 个环境红（`test_engine_plugins_godot_html`、`test_execution_remote`、`test_l3_release_hard_gate`、`test_single_chain_release_e2e`、`test_viz_topology`）本轮全部通过。
- 前端检查：`node --check` 对 `deliberation_frontend/app.js`、`studio_frontend/app.js`、`frontend/app.js`、`frontend/architecture.js`、`frontend/execution.js`、`frontend/screen.js` 均通过；`node tests/test_arch_viz_frontend.mjs` → `arch_viz_frontend_ok (641 checks)`；`node tests/ui_truth_frontend.test.mjs` → `ui_truth_frontend_ok`。
- `node tests/viz_topology_frontend.test.mjs` 直接运行会报 `ERR_INVALID_ARG_TYPE`（该脚本需由 `tests/test_viz_topology.py` 传入夹具路径）；门禁内 `test_viz_topology` 16 项通过（skipped=2），属预期，不是缺陷。

### 1.1 失败 1：`tests/test_check_presentation.py::CheckPresentationTests::test_fixed_release_game_passes`（L3 归属）

- 实测：`python tools/check_presentation.py release/html5/2026-12-21_xiyou-nverguo_v1.0.0_8814cdf/game --json` 返回 `passed=false`，10 条发现：`asset-path-label`（`src/modules/renderer.js:67`、`:72`）；`art-not-rendered src/`（美术资产存在但代码从不 `drawImage`）及 `art-002` 六个变体（`taishi_calm/taishi_probe/taishi_stern/sovereign_calm/sovereign_probe/sovereign_stern`）未被渲染代码按 variant 选取；`audio-not-played src/`（音频资产存在但无播放代码）。
- 原因：`tests/test_check_presentation.py:10` 将 `GAME` 固定为 2026-12-21 的旧归档包；该旧包是旧式路径清单渲染器（历史提交 `ac30e21`、`32b9943`）。测试文件与 `tools/check_presentation.py` 由 `da7a1b4`（L3，bornshine）新增；同一提交新增的 `release/html5/2026-12-24_xiyou-nverguo_v1.0.1_presentation/game` 实测 `check_game` 通过（exit 0）。
- 结论：门禁红的直接原因是测试目标指向旧包，应改指新包或由 L3 决定处置；**`tools/` 与 L3 测试归属 bornshine，本会话未越界修改**。

### 1.2 失败 2：`tests/test_playwindow.py::PlaywindowTests::test_symlinks`（环境限制）

- `tests/test_playwindow.py:104` `(self.game / "link").symlink_to(secret)` → `OSError: [WinError 1314] 客户端没有所需的特权。`
- 原因：当前 Windows 会话无创建符号链接权限，属环境限制；其余用例通过。

## 二、未完成项代码核对（只读）

1. **证据预算自动分片 / 摘要续读：未实现（L2 待办）**
   - `se_contracts/level2_qa.py:2425-2436`：当 `truncated_key_files` 非空且契约存在时，直接抛出 `OrchestratorError("ERR_L2_QA_EVIDENCE_INCOMPLETE", "独立审阅所需关键文件超出证据预算，证据不全（NO_VERDICT），可扩充预算或分片续读后重试。", {... "verdict": "NO_VERDICT", "retryable": True, "retry_after_evidence_expansion": True ...})`。没有自动分片或摘要续读逻辑。
   - `docs/reports/12_21_item53_structural_repair_report.md:102` 与 `12_21_item53_task4_5_report.md:76` 均明载未实现。该文件属共享底座 `se_contracts/`，改动需双签。
2. **G2 重冻结完整 L2→L3 重派：代码在，端到端测试缺（L2 待办）**
   - `orchestrator/engine.py:4979-5006`：人工判 `requires_scenario_refreeze` → 置 `APPROVED_PENDING_SCENARIO_G2`，写 `pending_scenario_adjudications`，发 `CRITERIA_CHANGE_ADJUDICATED`。
   - `orchestrator/engine.py:3358-3527`：`_approve_scenarios` 处理 pending 场景，重发布 `published_plan`、置 `APPROVED`、`grant.update(status="REWORK_REQUESTED", rework_task_ids=[...], criteria_change_id=...)`、发 `APPROVE_CRITERIA_CHANGE`。
   - 现有覆盖：`tests/test_ccr_general_adjudication.py:151-178`（批准后停在 `APPROVED_PENDING_SCENARIO_G2`）、`tests/test_orchestrator_bug_audit_fixes.py:1000`（pending_scenario 校验 `published_plan`）；没有验证重冻结后下一次派发真正向 L3 下发新 E1/授权并收敛的整链测试。
3. **真实 API / L1 Canary：见下一节，被 L3 工具模型清单卡住**。
4. 其余 §3 登记的已闭环项（两轮审计 20 模块、接缝治理、CCR 三项边界等）本轮全量门禁未见回归。

## 三、真实 API 尝试（本机 magpie 网关，隔离目录）

- 环境：本机 `127.0.0.1:3425` 已有 magpie 网关运行（`/v1/models` 返回 56 个模型）；本进程无 `MAGPIE_API_KEY`，但回环网关无需密钥即可调用。已用真实请求验证可用模型：裸名 `qwen3.8-max`、`glm-5.4`、`deepseek-v4.1-flash`、`qwen4-max`、`kimi-k3.1-pro`、`glm-5.3`、`qwen3.7-plus` 以及 `auto/deepseek-v4.1-flash`、`auto/glm-5.4` 均返回 200。
- `python tools/run_fullchain_godot.py dry-config` → exit 0，输出 `DRY-CONFIG OK: 无禁止模型、无 auto/* magpie 名、密钥只以 env 名出现`（日志 `dry_config.log`）。但该检查只做命名规则断言，不探测模型是否真实存在并在网关可用。
- **真实 L1 尝试**：在隔离运行目录 `.team/l2_run_20261224/fullchain_try` 设置 `SE_API_BASE=http://127.0.0.1:3425/v1`、`SE_REAL_API_KEY=local-loopback-placeholder`、`SE_GODOT_EXECUTABLE=<Godot 4.7.2 console exe>`，执行 `python tools/run_fullchain_godot.py l1`（日志 `fullchain_l1_try.log`，退出码 1，耗时约 8 分钟）。
  - 实际进展：11:19:38 启动；11:27:23 到达 `STEP1_CARD_PICK`；11:27:39 锁定玩法柱并进入 `STEP2_SKELETON_REVIEW`。隔离目录已生成真实模型产出的 3 张玩法卡、`STEP1_CARDS_DRAWN`、`STEP1_FUSION_CHECKED`（`overall=ADAPTABLE`）、`STEP1_PILLAR_LOCKED` 事件，证明 L1 真实模型调用与状态机在前段可走通。
  - 失败：`STEP2_PIPELINE_FAILED`，`error_code=ERR_STEP2_DRAFT_FAILED`，原文 `API 调用失败 (compatible/qwen3.7-max)：HTTP 404: {"error":{"code":null,"message":"magpie knows no model \"qwen3.7-max\"; did you mean opencode-go/qwen3.8-max, opencode-go/qwen3.7-plus, opencode-go/qwen3.8-flash? ...`。随后 `step2_merge_and_verify` 连续 3 次报 `ERR_STEP2_NO_SKELETON`（`deliberation/step2_skeleton.py:1198`），脚本 `run_l1` 第 313 行抛出未捕获异常退出。
  - 根因：`tools/run_fullchain_godot.py` 硬编码的模型池与当前网关不一致。已实测不存在的名称：`qwen3.7-max`（lead_designer、card_pool、feasibility、roundtable、tree_fill 及 `build_roster.dispatch`）、`qwen3-coder-flash`（card_pool、reviewer tech、conflict_triage、specialists system/audio）、`kimi-k2.7-code`（reviewer art、merge、total_qa fallback、qa_verifier fallback）、`deepseek-v4.1-flash-1214`（reviewer art）。`glm-5.3` 可用，故 Step1 部分调用成功，掩盖了配置过期。
  - 归属：`tools/run_fullchain_godot.py` 属 L3（bornshine）工具；本会话只做隔离实跑取证，未改脚本、未做模型映射替换（那会改变验收路由口径）。既有 live Studio（PID 48692，`127.0.0.1:8080`，status 显示 three layers live，含 `proj-546523`、`proj-6cd5b6` RUNNING 与 `xiyou-nverguo` PAUSED）未被触碰。
- 因此：真实 API 的 L1 Canary / L2 全链仍未完成；本次只证明网关与 L1 前段真实调用可用，并定位到工具模型清单过期这一直接阻断点。

## 四、问题清单与归属

| 编号 | 等级 | 问题 | 归属（AGENTS §4.3） | 建议动作 |
|---|---|---|---|---|
| 1 | 阻断真跑 | `tools/run_fullchain_godot.py` 模型池硬编码 `qwen3.7-max`、`qwen3-coder-flash`、`kimi-k2.7-code`、`deepseek-v4.1-flash-1214`，当前网关不存在，L1 Step2 在 `ERR_STEP2_DRAFT_FAILED` (HTTP 404) 失败 | L3 `bornshine`（`tools/`） | 由 L3 将脚本/L1、L2、L3 配置对齐当前网关 `/v1/models`，或改用动态模型配置；更新后重跑 L1 迷你 Canary |
| 2 | 测试缺陷 | `test_check_presentation.py` 指向 2026-12-21 旧归档包导致门禁 1 失败，新 2026-12-24 包检查通过 | L3 `bornshine`（`tools/check_presentation.py`、对应测试、`release/`） | 改指新包或按 L3 口径处置 |
| 3 | L2 待办 | 证据预算自动分片/摘要续读未实现，超限仅 `ERR_L2_QA_EVIDENCE_INCOMPLETE` (NO_VERDICT) | L2 `osjkasi` + 共享 `se_contracts/`（双签） | 若确需自动分片，单独建任务并双签；否则在 §3 明确保留为已知限制 |
| 4 | 测试缺口 | G2 重冻结只有计划/批准级测试，缺 L2→L3 重派端到端验证 | L2 `osjkasi` | 补确定性端到端测试（无 API 也可先覆盖重派新 E1 路径） |
| 5 | 环境 | `test_playwindow::test_symlinks` 因 Windows 无 symlink 特权报 `WinError 1314` | 测试执行环境 | 在具备符号链接权限/开发者模式的环境复跑，或由测试维护方改夹具；非产品缺陷 |
| 6 | 已通过 | L0 全量其余 130 个模块（含全部 L2 模块）通过，前端检查通过 | — | 无需动作 |

## 五、证据路径

- L0 全量日志：`.team/l2_run_20261224/full_gate.log`（UTF-8 片段 `full_gate.utf8.log`）
- dry-config 日志：`.team/l2_run_20261224/dry_config.log`
- 真实 L1 尝试日志：`.team/l2_run_20261224/fullchain_l1_try.log`
- 真实 L1 隔离运行现场：`.team/l2_run_20261224/fullchain_try/l1/.deliberation/one-click-door-godot/`（`session.json`、`events.jsonl`、`discussion_chat.jsonl`）
- 本报告：`docs/reports/12_24_L2_pending_verification_report.md`

# item 53 结构性修复任务包 — 任务 4/5 交付报告（2026-12-21）

工作区：`bornshine/root-causes-1221`，基线 `6c071a6e85c2290859c06f9bce0fde9fa51af26d`。
任务 1/2/3 与附带小项提交 `01956a7` 已先普通快进推送 `bornshine` 与 `new-SE`
（推送前两分支均为 `6c071a6`）；随后完成任务 4/5 并再次普通快进推送最终 HEAD。
未 force push、未推标签、未触碰 `main`、未读取/修改 `orchestrator_runtime.yaml` 值。

## 一、已完成（逐项）

### 任务 4：契约从治理账本变执行事实源（`afba83a` / `9042304` / `2ac3247`）

| 步骤 | 提交 | 内容与证据 |
|---|---|---|
| 4.1 编译产出可执行条款 | `afba83a` | `compile_contract` 新增契约定性映射：按工种+意图绑定注册表 `check_id`、`thresholds`（TARGET range 解析为数值上下限+单位）、`measurement`/`evidence_spec` 结构化证据、`compiled/uncompiled/uncompiled_code/reason`；无法映射或 TARGET 无有效 range 显式 `uncompiled` + 顶层 `compile_warnings`（`contract_context` 透传），不再静默归为 qa_rubric；`republish_contract` 保留 `compile_warnings`。既有 37 项契约/迁移/CCR 定向回归通过。 |
| 4.2 检查器消费契约项 | `9042304` | 新增 `se_contracts/contract_checks.py`：按契约项 `check_id`、TARGET range 数值、场景回放结果确定性判定并回填逐项 verdict（`contract-strength-eval/v1`），记录 `measured/source/blocking/effective_result`。 |
| 4.3 QA 判卷消费 strength | `9042304` | L2 QA 真实 API 与 mock 分支均接入 `apply_contract_strength`：HARD 失败必 FAIL；TARGET 按 range 数值判定（超 range FAIL / 内 PASS，覆盖 QA 语义自述）；ADVISORY 失败降级为 advisory finding 不阻塞；`contract_checks` 四布尔增加确定性事实覆盖（`qa_self_report_overrides` 留痕），确定性证据与 QA 自述冲突以确定性为准；verdicts/overrides/advisory 汇总进 QA notes。 |
| 4.4 生产者提示词由契约生成 | `2ac3247` | 新增 `contract_acceptance_prompt(ctx)` 从 `acceptance_items`（strength/check_id/thresholds/compile_warnings）与 `state_event_contract` 注入验收段；删除 `service.py` 中 Godot/HTML SYS 提示词的游戏专属硬编码状态名、事件名与数值常量（`GODOT_SYS_RULES`/`SYS_PRODUCE_RULES` 改为契约驱动通用规则）；`context.py` 音频绑定示例去游戏专属状态名；共享层游戏硬编码隔离：`level2_qa` SYS 反驳/QA 口径支持通用契约画像并保留遗留题材白名单，`scenario_runner` 遗留场景模板按白名单隔离，`contracts_builder` 输入词表标注为遗留词典白名单（通用 ASCII/摘要兜底保留）。 |
| 4.5 遗留入口补 `published_plan` | `2ac3247` | `e8_receiver.receive_e8_package`/`run_l2_group_reviews`、`engine.run_qa_final`、`execution_plane/revision.source_input`/`_dispatch` 补齐 `published_plan` 与冻结数值接地模式；无编译契约回退 L1 原文时显式 `NO_COMPILED_CONTRACT_RAW_L1_FALLBACK` 日志告警 + 生产者提示显式回退说明（不新增 context 顶层键，保持旧指纹键集合兼容）。 |
| 4.6 SYS 反驳兜底过渡化 | `2ac3247` | 保留 `_refute_sys_contract_claim` 兜底，新增 `sys-rebuttal-metric/v1`（`get_sys_rebuttal_metrics`，触发 clause/finding 计数、原因分桶、`transitional=true`）并写入 L2 QA notes `[sys_rebuttal_metric]`。 |

验收测试：`tests/test_contract_execution.py`（12 项）覆盖编译绑定/uncompiled 告警（含 TARGET
无 range 负例）、HARD/TARGET/ADVISORY 判定、确定性证据覆盖 QA 自述（完整 L2 QA API 路径）、
硬失败不因 QA PASS 放行、非西游题材「咖啡店环境音」迷你契约全链判定、生产者提示词契约生成与
硬编码清理、SYS 反驳指标与通用契约画像。既有 `test_l2_qa_contract_gate`、`test_qa_grounding`、
`test_bootstrap_skeleton_review`、`test_execution_ai` 等相关回归通过（SYS 提示词旧断言更新为
契约驱动新口径）。

### 任务 5：统一三引擎回放语义（`c384c03`）

- 语义基准：Python 解释器（`_apply_generic_transition_rules` + 结构校验），理由与差异见
  `docs/12_21_replay_semantics_alignment.md`。
- 对齐五处边界：
  1. **mode 缺省**：Godot 改为仅规则与动作都声明非空 mode 且不等时跳过，与 Py/mjs 一致；
  2. **输入 ID 归一**：mjs 新增 `canonInput`（空白裁剪、`IN_IN_` 折叠、`IN_SE_DRIVE/SE_DRIVE→se_drive`），
     用于规则匹配、动作输入与声明输入校验；
  3. **save/load**：Godot 模板新增一等 save/load（快照/恢复状态，不产生事件）；
  4. **frame_policy**：Godot 模板新增 `break_priority_event` + `suppressed_on_break` 同帧压制；
  5. **恒真/空 transitions 拦截**：Godot 模板新增 `_scenario_tautology_reason` 与空 transitions
     拦截；Python 补空 transitions 拦截并在结构拒绝时不应用规则（与 mjs/Godot 输出一致）。
- 常驻夹具 `fixtures/replay_semantics/fixtures.json`（9 用例覆盖五处边界，每边界含对齐前后
  对照字段）；`tests/test_replay_semantics_consistency.py`（4 项）：夹具完整性、Python+mjs
  全跑与夹具期望及彼此一致、Godot 模板五边界规则静态断言、Godot 运行一致性（无 CLI 时 skipped）。
- Godot 发布入口强度差异写入发布证据：`execution_plane/release_evidence.py` 定义
  `ENTRY_VERIFICATION_STRENGTH`（HTML `REAL_BROWSER_POINTER_CLICK_OBSERVED_STATE`；Godot
  `HEADLESS_DIRECT_SE_DRIVE_CALL`），`total_merger.py` 写入 release evidence，
  `verify_entry_evidence` 校验匹配，文档明示差异（Godot 未补 `InputEvent` 注入路径）。

### 推送记录与提交清单

- 现有任务 1/2/3 成果：`01956a7` 普通快进推送 `origin/bornshine` 与 `origin/new-SE` 均为
  `01956a77439a9827a99f463467cdfbcb0cb28506`。
- 本次任务 4/5 新增本地提交：`afba83a`、`9042304`、`2ac3247`、`c384c03` 及本报告/AGENTS 同步提交；
  最终推送后见交付回执中的远端 SHA。

## 二、定向与全量测试证据

- 定向：`tests/test_contract_execution.py`（12 项）通过；`tests/test_replay_semantics_consistency.py`
  4 项通过 / 1 skipped（本机无 Godot CLI 的 Godot 运行一致性用例，Python+mjs 全跑通过）；
  另通过 `test_l2_qa_contract_gate`、`test_qa_grounding`、`test_bootstrap_skeleton_review`、
  `test_execution_ai`、`test_scenario_author_resilience`、`test_l23_scenario_policy`、
  `test_door_dispatch_scenarios`、`test_context_slimming`、`test_acceptance_contract_v3`、
  `test_migration_contract_chain`、`test_ccr_boundary_flows`、`test_ccr_general_adjudication`、
  `test_single_chain_release_e2e`、`test_l3_release_hard_gate`、`test_total_merger` 等全量门禁覆盖。
- 全量门禁 `python tools/test_gate.py full --jobs 8`（2026-12-21）：
  - **113 modules / 112 passed / 1 failed**（唯一失败为既有 `test_model_pool` 2 项本地设置夹具缺失
    `.deliberation/_runtime_settings.json`、`.orchestrator/_qa_settings.json`）；
  - **1115 ran / 17 skipped / 2 failures / 0 errors**；
  - 对照上一轮基线 111 modules / 1099 ran / 16 skipped / 2 failures：新增 2 个测试模块 16 项，
    新增 1 项 skipped 为本机无 Godot CLI 的可选用例，**无新增失败或错误**。

## 三、验证边界、未完成项与下一步

- **验证边界**：本机实际运行覆盖 Python 单测/集成与 Node mjs 回放解释器；全量门禁模型层多为
  确定性桩，未使用真实付费模型重跑收敛，不宣称真模型全链路 RELEASED。
- **未完成**：
  1. 证据预算自动分片/摘要续读未实现（当前仍为超限降级可重试 `evidence_incomplete/NO_VERDICT`）；
  2. SYS/场景类 CCR 人工批准后的 G2 重冻结完整 L2→L3 重派链路未真跑验证（计划级重冻结登记
     已有测试）；
  3. 本机无 Godot 4 CLI，Godot 回放运行一致性用例 skipped（模板、夹具与测试代码已落地）；
     Godot 发布入口未补 `InputEvent` 注入路径（以 `verification_strength` 标注强度等级）。
- **当前卡点与下一步**：先在装有 Godot 4.x 的机器补跑
  `python -m unittest tests.test_replay_semantics_consistency -v` 让 Godot 用例转绿；随后推进
  证据预算自动分片续读与 G2 重冻结 L2→L3 整链真跑，最后再到真实模型全链路收敛与 RELEASED。

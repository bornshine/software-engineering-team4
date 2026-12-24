# L2→L3 真实 API 全链 realrun9 报告（2026-12-24）

- 档位：L2 完整全链真 API 验收（隔离 runtime root，真实网关 `http://127.0.0.1:3425/v1`，Godot 4.7.2 console exe headless）
- 结论：**未 RELEASED**。真实 L1 handoff 冻结成功 → 真实 L2 建图（LLM）成功 → 场景审批 → 发布计划 → L3 真生产 24 波 → 唯一成功组 TG-BOOTSTRAP-TECH（TECH-001 PASS→APPROVED）→ 之后 SYS-001 47 版仍不通过 L1 场景回放、3 轮收敛硬闸挂起 → STOP（必备组未全激活）。
- 当日提交：`11404ce`、`af49e2e`、`d9cac86`、`00d71fe`（均本地提交，未推送）。

## 一、L1（真实 API）

- 运行目录 `.team/l2_resolve_20261224/realrun1`，日志 `.team/l2_resolve_20261224/realrun1_l1_resume.log`。
- `[14:29:56] L1 step4 passed True fuse False issues 2` → `[14:29:57] L1 handoff frozen .../realrun1/l1/handoff/one-click-door-godot/v1.0.0 8425a9ba5b678534`。
- 修复：Step4 黑名单误杀冻结骨架中的引擎词 → `deliberation/step3_tree_fill.py` 注入 `FROZEN_CANONICAL_RULE`，`deliberation/engine.py` 自动修复清洗骨架/全部 deliverable 文本；空正文 200 按传输重试。

## 二、L2 建图（真实 LLM，无确定性回退）

- 历次失败（均未授权 `--allow-arch-fallback`）：realrun4 `E_LLM_CALL: 第 3 轮模型调用失败: HTTPError: HTTP Error 502: Bad Gateway`；realrun6 `E_MODULE_TASK_MISMATCH`；realrun7 `E_MODULE_TOO_LARGE: M01-A(7 tasks)`（新增按工种拆模块自愈）；realrun8 缺 `SE_GODOT_EXECUTABLE`（设 `D:\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64_console.exe`）；realrun9 成功：
  - `[15:51:26] L2 arch source llm_repaired model opencode-go/deepseek-v4.1-flash fallback_reason None`
  - `[15:56:11] scenarios approved (operator auto)` manifest `21464fc3389183f2`
  - `[15:56:12] published plan 64153aa80384f1db`，16 组（TG-BOOTSTRAP-TECH、TG-M01-A…TG-M05-B、TG-INTEG-RUNTIME），56 任务
  - seam_checkpoints：XINTEG-STATIC-01

## 三、L3 执行（真实生产）

| 组/任务 | 结果 |
|---|---|
| TG-BOOTSTRAP-TECH / TECH-001 | 15:58:08 delivered → 15:58:09 TECH_ACCEPTED → 15:58:10 activate → **APPROVED**（1 版通过） |
| TG-M01-A（NAR-COPY-SCN-002、REQ-ART-SCN-002、SYS-001） | 07:56–18:00 共 24 波未完成；SYS-001 是唯一残留门槛 |
| 其余 14 组 | 依赖 TG-M01-A，未激活 |

- 用量（execution_usage）：bootstrap auth 3 calls / 0.097662；TG-M01-A auth 116 calls / 2.302384、cap 105000 已 reserved 100500、`http_429: 34`（多波 qwen4-max/qwen3.8-max 限流失败 `ERR_EXEC_AI_PROVIDER`）。
- 运营动作（证据在 execution.sqlite3 execution_events）：`god_disposition` seq198（08:55:37Z，round1）、seq606（09:50:43Z，round2）两次 `operator_auto_approver` RETRY_ORIGINAL 解挂（`boss_authorized_limited_attempts_one-click-door-godot`）；同时 24 次 `budget cap bumped (operator)`（100500→105000）。**第 3 次挂起后未再解挂。**

## 四、最终卡点（SYS-001）

- 终态：`state WAITING_DISPOSITION`，generation 67，versions 47（全部 REJECT，无通过），`autorun_retry_count 7`，`state_revision 233`。
- blocking：`block_id ab944e24-d4e7-42b1-86b5-4140d293674d`，kind `convergence_gate`，round 3，level 3，verdict REJECT，blocked_since `2026-12-24T10:00:39Z`；gate `{gate: same_failure_fingerprint, threshold: 2, consecutive: 2, fingerprint: 9d21adee11ed7bacf49412c583467696}`；reason「同一任务连续 2 次同错误指纹（same_failure_fingerprint）未收敛，已硬停车挂起待人工裁决。」
- 3 次 `item_parked_for_human`：seq 195（08:55:24Z，round1，block 597164c6…，fp f7bbd4b5…）、seq 603（09:50:24Z，round2，block 31835eb1…，fp b5a5f302…）、seq 696（10:00:39Z，round3）。
- 第 47 版（attempt 47）`SYS.L1.v1` FAIL，13 条 failed_checks（SC02/SC05/SC06 各 4 条 + 1 条定位行）：
  - `SYS001-SC02-EXTERNAL-FINISH-EQUIVALENT: 期望 ST_SE_STATE="won"，实际="playing"`；`期望 ST_FOCUS_TARGET="verdict"，实际="button"`；`期望触发事件 EVT_DOOR_WON 未触发（实际=["EVT_FINISH_REQUESTED","EVT_REWRITE_WINDOW_CLOSED","EVT_DOOR_OPEN_STARTED"]）`；`期望触发事件 EVT_VERDICT_RESOLVED 未触发`
  - `SYS001-SC05-CANDIDATE-STRIP-OPEN-PRESS-WINS-LANDSCAPE: 期望 ST_SE_STATE="won"，实际="playing"`；`期望 ST_REWRITE_WINDOW_OPEN=false，实际=true`
  - SC01 / SC03 / SC04 PASSED。
- 复跑器：真实 Godot 4.7.2 console exe `--headless --path . --script res://tools/scenario_replay.gd`（`sys_replay.run_mode REAL`，6 场景，scenario_bundle_sha256 28c60b63…）。
- 机理观察（供负责人定位）：最新产物把 `inputs` 写成 `["IN_PRESS_BUTTON","IN_CONFIRM_RESTART","IN_SE_DRIVE_ACTION","IN_PICK_GATE_WORD"]`（`IN_PICK_GATE_WORD` 属 SYS-002），并且 `eval_mode: staged` 下 `phase: post` 过渡未生效（SC02 一次 finish 后停在 playing）。此前 v24、v36 曾 SYS.L1 PASS（0 failed）但被 `AI.REVIEW` 驳回。

## 五、门禁与测试

- 全量 `python tools/test_gate.py full --jobs 8`（15:01–15:15，`.team/l2_resolve_20261224/full_gate_after_gate_timeout.log`）：**133 模块 / 133 通过 / 0 失败；1294 ran / 17 skipped / 0 failures / 0 errors；840.13s；PASS**。
- 该次门禁在 15:26 之后的 planner 拆模块/新回归改动**之前**（当时只另跑了 `tests.test_v6_architecture` 23 OK 与 arch repair 22 OK）。
- **补跑（最新源码，含 17:26 三提交）**：`python tools/test_gate.py full --jobs 8`，18:11–18:24，`.team/l2_resolve_20261224/full_gate_final_1811.log`：**133 模块 / 133 通过 / 0 失败；1297 ran / 17 skipped / 0 failures / 0 errors；796.63s；PASS**。
- 前轮修复：`test_check_presentation.py` 改指 12-24 新包；`test_playwindow::test_symlinks` 无权限时 skip；`test_total_merger` 偶发超时经单跑通过（`.team/l2_resolve_20261224/test_total_merger_targeted.log`）。

## 六、未闭环项

1. **SYS-001 需负责人拍板**：第 3 轮收敛硬闸，自动审批不得重开；需决定是否按「验收标准不变」再授权一轮，或修改契约/场景口径（须走 G2/TARGET 变更路径）。
2. 证据预算自动分片/摘要续读仍未实现（`se_contracts/level2_qa.py:2425-2436` 抛 `ERR_L2_QA_EVIDENCE_INCOMPLETE`）。
3. G2 重冻结 L2→L3 重派端到端测试仍缺（代码在 `orchestrator/engine.py:4979-5006`、`:3358-3527`）。
4. ~~最新源码改动后未重跑全量门禁~~ → 已在 18:11–18:24 补跑 133/133 PASS（`full_gate_final_1811.log`）。

## 七、证据路径

- 主日志：`.team/l2_resolve_20261224/realrun9_l2l3.log`
- 执行状态：`.team/l2_resolve_20261224/realrun9/real/exec/execution.sqlite3`（execution_plans.state、execution_events、execution_usage）
- L2 状态：`.team/l2_resolve_20261224/realrun9/real/orch/one-click-door-godot/{session_state.json,architecture_plan.json,e1_e8_state.json,events.jsonl}`
- L1 handoff：`.team/l2_resolve_20261224/realrun1/l1/handoff/one-click-door-godot/v1.0.0`
- 门禁日志：`.team/l2_resolve_20261224/full_gate_after_gate_timeout.log`
- 最终门禁日志（最新源码）：`.team/l2_resolve_20261224/full_gate_final_1811.log`

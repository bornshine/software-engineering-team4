# item 53 结构性修复任务包 — 交付报告（2026-12-21）

工作区：`bornshine/root-causes-1221`，基线 `6c071a6e85c2290859c06f9bce0fde9fa51af26d`。
本地提交，未推送、未做 GitHub 写入；`orchestrator_runtime.yaml` 未读取/修改/提交。

## 一、逐项状态与提交

| 任务 | 状态 | 提交 | 定向证据 |
|---|---|---|---|
| 任务 1 G2 迁移重发布保留契约变更链 | 完成 | `1347e05` | `tests/test_migration_contract_chain.py` 3 项 |
| 任务 2 CCR 通用裁决闭合 | 完成（SYS/场景类批准后保留待 G2 重冻结机制，未真跑完整重冻结派单） | `718a796` | `tests/test_ccr_general_adjudication.py` 9 项 |
| 任务 3 投影/漂移自愈回路 | 完成（机制与定向测试；真实远程回执链路未真跑） | `e05b61b` + 回归修复 `0b57213` | `tests/test_projection_recovery.py` 5 项 |
| 附带小项 | 完成 4 项（证据预算仅降级可重试 NO_VERDICT，未实现自动分片续读） | `fde4b0c` | `tests/test_incidental_ccr_security.py` 2 项 + 协议/CCR 回归 |
| 任务 4 契约从治理账本变执行事实源 | 未开始 | — | 下一步 |
| 任务 5 统一三引擎回放语义 | 未开始 | — | 下一步 |
| AGENTS.md 状态同步 | 完成 | `c81fea9` + 本报告提交 | — |

## 二、关键实现摘要

### 任务 1（`1347e05`）
- `se_contracts/acceptance_contract.py`：新增 `republish_contract`、`MIGRATION_REPUBLISH` 回放分支；重发布保留旧 `change_log` 全链、契约版本 = 旧版本 + 1、追加带人工 actor/签名/原因/场景审批快照的迁移记录；L1 原文任务/条款/强度/范围与旧契约或变更链回放不一致时显式报
  `ERR_ACCEPTANCE_CONTRACT_L1_DRIFT` 待人工裁决，不静默覆盖；无法重放/篡改前缀被拒收。
- `se_contracts/release_plan.py` / `orchestrator/engine.py`：`publish_plan`/`build_acceptance_basis` 支持 `previous_contract` + `migration`；G2 `_approve_scenarios` 重发布传入旧契约与审批签名；旧计划无契约保持 `compile_intent=False` 不编译。
- `execution_plane/service.py`：`_adopt_plan_migration` 识别迁移记录，重放校验一致后采用；`validated_predecessors` 支持迁移代次并正确回推。

### 任务 2（`718a796`）
- 新增 `normalize_human_adjudication` / `apply_human_adjudication_plan` 与
  `POST /api/projects/<id>/execution/criteria-change-requests/<rid>/adjudicate`
  （引擎 `adjudicate_criteria_change`）：复用 `require_human_signature`，裁决记录绑定
  `request_sha256`、`adjudication_binding_sha256`、计划与验收依据摘要；无签名、自动主体、
  摘要不符、旧依据均拒绝。
- 权限边界：`CLARIFY`/`TIGHTEN`/`RELAX_OUT_OF_ENVELOPE` 及策略未启用/达上限时的
  `IN_ENVELOPE_TARGET`/`EQUIVALENT_MEASUREMENT` 可人工批准或驳回；
  `RELAX_OUT_OF_ENVELOPE` 标记超包络人工批准与受影响组重派/旧验收作废；
  HARD 放宽由接口硬拒 `ERR_CRITERIA_ADJUDICATION_HARD_RELAXATION`（人工也不可批准）；
  `L1_CHANGE` 人工批准被拒 `ERR_CRITERIA_ADJUDICATION_L1_REQUIRED`。
- SYS/场景类人工批准保持 `APPROVED_PENDING_SCENARIO_G2`，不直接改计划；G2 `_approve_scenarios`
  重新冻结后转 `APPROVED` 并重派（登记 `effective_via=g2_scenario_refreeze`）。
- L1_CHANGE 关闭：新增 `record_delta_rfc_outcome` 与
  `POST /api/projects/<id>/change-requests/<cr>/outcome`；另有新 handoff `spec_version`
  与 `base_spec_version` 不同时自动 RESOLVED；RFC 驳回同步 REJECTED；均留痕事件。
- L3 阻塞收窄：`_criteria_change_pending` 仅按任务判定；deliver/receive/activate 不再被
  CCR 整组冻结；claim/submit 仅阻塞相关任务；交付载荷显式携带 `pending_criteria_changes`
  清单并透传到 L2；新增 `APPROVE_CRITERIA_CHANGE` 控制指令及 L3 处理。

### 任务 3（`e05b61b` + `0b57213`）
- L2 `_recover_l3_projection_issues`：投影问题发 `L3_PROJECTION_ISSUE_DETECTED` 告警并落
  state；每次自动恢复写 `projection_recovery_audit`（原因、动作、前后状态、
  `actor=system_auto_recovery`）并发事件；同一问题限 2 次，超限写
  `projection_escalations`、`human_required=true` 并挂起等人工。
  - `activation_not_projected`：仅在已有 E8 `TECH_ACCEPTED` 回执且已有人工激活批准
    （`approved_by`/`activated_at`）时自动补投影，不绕过 E8/人工激活门。
  - `authorization_drift`/`upstream_receipt_drift`：仅上游回执确已变化且经复用
    `validate_merge_audit_receipt` 验真、本组产物摘要未变、任务范围未变时自动重派重签，
    否则升级人工；伪造回执拒绝自动。`baseline_drift` 同边界自动重绑，否则升级。
- L3 `_inflight_tasks_for_project` 与 `_can_claim` 统一 `_claim_live`/`_item_inflight`
  过期判据，过期 EXECUTING 自动释放回 QUEUED 并写 `roster_recovery_audit`，同问题最多
  2 次后挂起升级；授权过期在交付/动作路径按“真实回执变更 + 产物未变 + 范围未变”自动续期
  重签（`recovery_audit` 留痕），回执不可验证/产物已变/超限均升级人工。

### 附带小项（`fde4b0c`）
- L2 入站 `require_signature=bool(protocol_key) or require_incoming_signature`，配 key 即强制。
- `independent_reviewers` 未配置（None/空）时禁用独立复核批准并发
  `CRITERIA_REVIEW_UNCONFIGURED` 告警。
- L3 CCR 事件补充 `evidence_files`/`failed_checks` 快照，L2 接收时独立回查请求证据的
  文件摘要与失败检查，不一致拒收。
- L2 QA 关键文件摘录超预算不再硬阻断，转为
  `ERR_L2_QA_EVIDENCE_INCOMPLETE`（`reason=evidence_incomplete`、`verdict=NO_VERDICT`、
  `retryable=true`）。

## 三、全量门禁与基线对照

最终 `python tools/test_gate.py full --jobs 8`：

- 模块：111 total / 110 passed / 1 failed（基线 107 模块；新增 4 个测试模块，共 19 项新测试）。
- 用例：1099 ran / 16 skipped / 2 failures / 0 errors（基线 1080 ran / 16 skipped / 2 failures / 0 errors）。
- 唯一失败为既有 `test_model_pool` 2 项本地真实设置夹具缺失
  （`.deliberation/_runtime_settings.json`、`.orchestrator/_qa_settings.json`），与基线一致；
  无新增失败或错误。
- 定向回归另通过：`test_migration_contract_chain`、`test_ccr_general_adjudication`、
  `test_projection_recovery`、`test_incidental_ccr_security`、`test_acceptance_contract_v3`、
  `test_ccr_boundary_flows`、`test_protocol_security`、`test_decoupled_architecture`、
  `test_l3_release_hard_gate`、`test_single_chain_release_e2e`、`test_total_merger` 架构守卫。

## 四、真实环境验证边界

- 所有验证均在本机 Python 单元/集成测试与本地 HTTP/Edge 链（已有测试）层面完成，
  未使用真实付费模型重跑收敛，未新做真模型全链路 RELEASED。
- 本机缺 Godot 4 CLI，Godot 真实入口相关既有测试仍为 skipped；任务 5 尚未实施。
- 未推送任何提交，未修改/读取 `orchestrator_runtime.yaml` 密钥值。

## 五、未完成项与下一步

1. **任务 4（契约从治理账本变执行事实源）未开始**：按任务包分步做编译产出可执行条款
   （`check_id`/阈值/证据结构化、`uncompiled` 显式告警）、确定性检查器消费契约项并回填
   verdict、QA `strength` 消费（ADVISORY 不阻塞/HARD 必 FAIL/TARGET 数值 range）、生产者
   提示词由契约注入并清理游戏硬编码、遗留入口补 `published_plan`、SYS 反驳兜底可观测化，
   并保持旧批次无编译契约兼容。
2. **任务 5（统一三引擎回放语义）未开始**：定语义基准（以 Py 解释器为准），对齐 mjs 的
   ID 归一与 Godot 的 mode 缺省/save-load/frame_policy/恒真与空 transitions 拦截，新增
   五处边界 fixture 的跨引擎一致性常驻测试与对齐前后对照，标注 Godot 验证强度。
3. 证据预算自动分片/摘要续读未实现（当前仅降级为可重试 NO_VERDICT）。
4. SYS/场景类人工批准后的 G2 重冻结完整 L2→L3 重派真实运行链路未真跑验证。

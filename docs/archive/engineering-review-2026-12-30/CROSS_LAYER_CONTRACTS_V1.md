# 跨层数据契约 v1（字段级规范）

| 项目 | 内容 |
| --- | --- |
| 编号 | CLD-001 |
| 版本 | 1.0.0-draft.2 |
| 状态 | 评议稿，尚未生成代码模型 |
| 上位规范 | [ENGINEERING_EXECUTION_SPEC.md](ENGINEERING_EXECUTION_SPEC.md) |

## 1. 通用约定

- 编码：UTF-8 JSON；未知字段默认拒绝（`additionalProperties: false`），新字段必须升 `schema_version`。
- 时间：UTC RFC3339，精确到秒或毫秒；持续时长使用非负整数秒或带精度的小时数，不在契约中混用。
- 标识：`project_id`、`req_id`、`module_id`、`task_id`、`group_id`、`candidate_id`、`receipt_id`、`transaction_id`、`decision_id`、`report_id` 均为非空字符串，匹配 `^[A-Za-z0-9][A-Za-z0-9_.:-]{2,80}$`。
- 哈希：小写 64 位十六进制 SHA-256。`candidate_sha256` 的计算输入是排序后的 `(relative_path, file_sha256, mode)` 列表，路径以 `/` 分隔，不得含 `..`、绝对盘符或反斜杠。
- 版本：`spec_version` 使用 `MAJOR.MINOR.PATCH`；`schema_version` 使用 `MAJOR.MINOR`。规则变化升主/次版本，兼容纠错升修订号。
- 枚举值区分大小写；新增枚举属于接口不兼容变更，必须同步更新本文件、机器 Schema 与契约测试。

## 2. 公共枚举

| 枚举 | 取值（v1） |
| --- | --- |
| `discipline` | `foundation`、`system`、`scene`、`art`、`audio`、`narrative`、`integration`、`release` |
| `requirement_kind` | `functional`、`scene`、`art`、`audio`、`narrative`、`constraint` |
| `acceptance_strength` | `hard`、`adjustable`、`advisory` |
| `acceptance_method` | `deterministic`、`static_analysis`、`browser_replay`、`engine_runtime`、`independent_qa`、`human_review`、`advisory` |
| `risk_tier` | `R0`（轻量）、`R1`（标准）、`R2`（关键）；分级与门禁规范源为 EES §7.3 |
| `node_status` | `pending`、`ready`、`running`、`awaiting_inspect`、`awaiting_review`、`awaiting_adjudication`、`blocked`、`dirty`、`merged`、`cut`、`released` |
| `task_status` | `pending`、`producing`、`awaiting_review`、`passed`、`rework`、`merged`、`blocked`、`cancelled` |
| `validity` | `valid`、`superseded`、`invalidated` |
| `verdict_truth` | `real`、`mock`、`none` |
| `outcome` | `merged`、`rejected`、`breaker_tripped`、`cancelled` |
| `decision_action` | `approve_task`、`return_task`、`approve_slice`、`skip_slice`、`exempt_slice`、`return_slice`、`micro_tweak`、`choose_adjudication`、`rollback`、`approve_release`、`return_release` |
| `transaction_state` | `preparing`、`verified`、`committing`、`committed`、`aborted`、`recovery_required` |

## 3. 对象 Schema

### 3.1 FrozenPlanBundle

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `schema_version` | string | 是 | `"1.0"` |
| `project_id`、`spec_version`、`canonical_sha256` | string | 是 | 哈希覆盖规范化后的 bundle 内容（排除自身与签名） |
| `issued_at`、`issued_by` | string | 是 | 签发人与时间；自动签发不得伪造人工签字 |
| `modules[]` | array | 是 | 3–8 项；每项含 `module_id`、`name`（1–40 字）、`primary_discipline`、`boundary`、`deliverable_req_ids[]` |
| `requirements[]` | array | 是 | 每项见下表；总数超出告警配额须显式记录 waiver |
| `highlight_anchors[]` | array | 是 | 2–4 项；含 `anchor_id`、`module_id`、`scenario_ref`、`req_ids[]`（非空且可解析） |
| `design_decisions[]` | array | 是 | 含 `decision_id`、来源（human/rule）、内容、影响需求；可为空数组 |
| `revision_lineage[]` | array | 是 | 含 `adjudication_case_id`、`base_spec_version`、`raw_human_request`、`affected_req_ids[]`、`diff_summary` |
| `signoff` | object/null | 是 | 人工确认时含 `actor`、`decided_at`、`bundle_sha256`；未确认必须为 null |

`RequirementItem` 必填字段：

| 字段 | 类型 | 约束 |
| --- | --- | --- |
| `req_id` | string | 项目内唯一 |
| `module_id` | string | 必须存在 |
| `primary_discipline` | discipline | 唯一主责；不得同时归属多个工种 |
| `kind` | requirement_kind | — |
| `description` | string | 15–160 字；只含一个可独立判定行为；禁止“且/并且/同时”连接两个独立规则（引用其他 `req_id` 除外） |
| `acceptance_strength` | acceptance_strength | `hard` 只表示该条款属于硬约束；是否在每个任务上自动阻断取决于 `acceptance_method` 与风险门，见下两行 |
| `acceptance_method` | acceptance_method | 见公共枚举；`deterministic`/`static_analysis`/`browser_replay`/`engine_runtime` 的确定性断言是全任务自动硬门；`independent_qa` 仅作为指定风险门（EES §7.3）的审校否决权，不是逐任务自动硬门；`human_review` 作用于约定人工门；`advisory` 只能搭配 `advisory` 强度 |
| `evidence_requirement` | object | `{type, threshold_or_checklist, artifact_selector}`；`hard` 不可为空 |
| `references[]` | array | 每项 `{target_kind, target_id, relation}`；被引用目标必须存在，跨工种规则只引用不复制全文 |
| `asset_refs[]` | array | 资产 ID；必须在 `asset_ownership` 中有归属 |
| `is_blocking` | boolean | 只对具体门禁实例求值：确定性方法在 `hard` 时恒为 true；`independent_qa` 仅在其风险门启用时为 true（R0 默认不启用）；人工门按产品约定；`advisory` 恒为 false。不得用该字段把独立 QA 自动提升为所有任务的无条件阻断门 |

### 3.2 WaveTaskPackage

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `schema_version`、`project_id`、`group_id`、`task_id`、`brief_version` | string | 是 | `brief_version` 每次重签递增 |
| `spec_version`、`spec_sha256` | string | 是 | 必须等于当前冻结包，否则不得派发 |
| `candidate_of` | string/null | 是 | 改派生自的切片候选；首次为空 |
| `discipline`、`required_skill` | string | 是 | 必须与 `owned_paths` 对应工种规则兼容 |
| `risk_tier` | risk_tier | 是 | 由规划器按 EES §7.3 判定；决定启用哪些真实运行门与独立 QA 风险门，缺失时不得派发 |
| `is_pilot_slice`、`is_human_inspect_anchor` | boolean | 是 | 亮点锚点引用须可追溯 |
| `inspect_mode` | enum | 是 | `stop` / `exempt` / `strict_per_task`（后二者按产品规则） |
| `est_minutes` | number | 是 | >0；用于预算与工期，不替代真实耗时 |
| `rework_round` | integer | 是 | >=0；每次返工递增，不从旧 attempt 继承 |
| `requirement_refs[]` | string[] | 是 | 1–6 条；存在且属于本任务主责范围 |
| `acceptance_criteria[]` | object[] | 是 | 每条 `{req_id, method, threshold_or_checklist, evidence_type}`；覆盖全部 `requirement_refs` 的硬约束 |
| `export_interfaces[]` | object[] | 是 | `{symbol, kind, signature_or_schema, consumer_refs[]}` |
| `asset_ids[]` | string[] | 是 | <=6；每个 ID 在 `asset_ownership` 中唯一归属本任务 |
| `owned_paths[]`、`allowed_write_paths[]`、`forbidden_paths[]` | string[] | 是 | 规范化相对路径/目录前缀；`owned_paths` 非空且两两不交，不能包含平台托管白名单之外的文件；`forbidden_paths` 至少覆盖其他任务写域 |
| `input_budget` | object | 是 | `{max_tokens, max_files, max_asset_bytes, max_tool_calls}` |
| `source_context_digest` | string | 是 | 本包实际附带上下文对象的哈希，供复现 |

### 3.3 CandidateArtifact

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `candidate_id`、`task_id`、`group_id`、`project_id` | string | 是 | 全局唯一，追加写入不可修改 |
| `produced_at`、`attempt_id`、`base_workspace_revision` | string/int | 是 | 失败尝试也保存并计入预算 |
| `producer` | object | 是 | `{model_id, model_family, prompt_version, parameters_digest}`；0-Token 生成注明 `scaffold/synth` |
| `files[]` | object[] | 是 | `{path, sha256, size, media_type, mode}`；路径必须在写域或平台托管白名单中 |
| `disclosures` | object | 是 | `{approved_scope[], actual_changed[], asset_changes[], out_of_scope[]}`；`out_of_scope` 非空即失效 |
| `evidence` | object | 是 | `{mechanical[], independent_qa, human_review[]}`；每项含检查器版本、通过、详情、证据哈希；`independent_qa` 仅在其风险门启用时要求，未启用记录 `not_applicable` 及原因，不得伪造成通过 |
| `candidate_sha256` | string | 是 | 覆盖文件列表与必要元数据 |
| `status` | enum | 是 | `draft` / `ready_for_review` / `accepted` / `rejected` / `superseded` / `invalidated` |

### 3.4 MergeAndVerifyReceipt

| 字段 | 类型 | 必填 | 约束 |
| --- | --- | --- | --- |
| `receipt_id`、`transaction_id`、`project_id`、`group_id`、`task_ids[]` | — | 是 | `transaction_id` 相同重试返回同一 receipt |
| `candidate_id`、`candidate_sha256`、`spec_version` | string | 是 | 必须与提交事务和当前策划一致 |
| `outcome` | outcome | 是 | 只有 `merged` 可推进 L2 |
| `committed_at` | string/null | 是 | 非 merged 可为 null；merged 必填 |
| `actual_minutes` | number | 是 | >=0，含失败尝试与返工 |
| `artifact_version`、`workspace_revision`、`snapshot_id` | int/int/string | 是 | merged 后均必须真实存在且一致 |
| `produced_files[]`、`asset_manifest_digest` | array/string | 是 | 实际提交字节；清单版本与事务一致 |
| `mechanical_checks[]`、`independent_qa`、`seam_check`、`browser_gate_id` | — | 是 | merged 时该任务风险等级适用的硬项全部通过；独立 QA 仅在其指定风险门启用时作为否决门检查（含具体规则/位置/证据缺陷才阻断），未启用须显式记录不适用而非通过；失败时必须带 `defects[]` 与 `error_fingerprint` |
| `preview_digest`、`verdict_truth` | string/enum | 是 | `verdict_truth` 区分 real/mock/none；mock 不得用于正式放行 |
| `idempotency_key` | string | 是 | 由 project/transaction/candidate/phase 稳定推导 |

### 3.5 ControlledRevisionOrder 与 DecisionRecord

- `ControlledRevisionOrder`：`order_id`、`adjudication_case_id`、`base_spec_version`、`trigger`、`problem_statement`、`raw_human_request`、`options[]`（每项 `option_id`、`summary`、`delta_minutes`、`affected_req_ids[]`、`dirty_node_ids[]`、`reusable_node_ids[]`、`cut_node_ids[]`、`requires_rerun`）、`selected_option_id`、`decided_by`、`decided_at`、`issued_spec_version`；一个案件只允许一条生效签发，重复提交返回原单。
- `DecisionRecord`：`decision_id`、`project_id`、`action`（decision_action）、`target_kind`、`target_id`、`target_version`、`target_sha256`、`actor`、`decided_at`、`reason`、`request_id`、`validity`、`invalidated_by`。人工退回/微调的 `reason` 必须非空且保留人工原文；系统生成的反馈不能写入为人工意见。

### 3.6 FinalVerificationReport、TransactionRecord 与 ErrorEnvelope

- `FinalVerificationReport`：`report_id`、`project_id`、`delivery_candidate_id`、`delivery_sha256`、`spec_version`、`workspace_revision`、`verdict_truth`、`hard_gates[]`、`independent_review`、`interaction_trace_id`、`log_digests[]`、`defects[]`、`release_ready`、`issued_at`、`expires_rule="any_bound_hash_changes"`。`release_ready` 只能由当前绑定校验推导，不能由客户端传入。
- `TransactionRecord`：`transaction_id`、`project_id`、`group_id`、`spec_version`、`base_revision`、`candidate_sha256`、`staged_manifest_digest`、`state`（transaction_state）、`decision_ids[]`、`expected_db_changes`、`created_at`、`updated_at`、`recovery_attempts`。`state=committing` 后不得退回 `prepared`。
- `ErrorEnvelope`：`code`（形如 `L3_CONFLICT`）、`severity`（info/warning/error/blocking）、`message`、`blocking`、`retryable`、`invalidated_ids[]`、`details`、`request_id`、`trace_id`。

## 4. 典型错误码

| code | 触发 | retryable |
| --- | --- | --- |
| `STATE_PRECONDITION_FAILED` | 当前状态不允许该动作 | 否，直到状态变化 |
| `DECISION_STALE` | 决定绑定的版本/哈希不再等于当前对象 | 否，需重新审阅 |
| `IDEMPOTENCY_KEY_REUSED` | 同键携带不同请求体 | 否 |
| `L3_WRITE_SCOPE_CONFLICT` / `ASSET_MANIFEST_CONFLICT` | 写域/资产 ID/路径归属冲突 | 否 |
| `L3_REVIEW_INVALID`、`L3_SEAM_CHECK_FAILED`、`L3_HARD_GATE_FAILED` | 提交前验证失败 | 否，失败候选保留 |
| `TRANSACTION_RECOVERY_REQUIRED` | 日志存在未完成提交 | 仅由人确认恢复 |
| `REPORT_BINDING_MISMATCH` | 终验报告与当前候选/版本/哈希不匹配 | 否，需重新终验 |
| `REAL_EVIDENCE_REQUIRED` | mock/none 结果尝试正式封版 | 否，需真实运行证据 |

## 5. 校验层与变更规则

1. Pydantic/TypeScript 模型只是运行期校验的一层；签发、派发、提交、封版四个边界必须执行完整 Schema 与跨字段不变量检查。
2. 新增字段先改本规范与机器 Schema，再同步后端模型、前端 `src/api/*` 和 `contracts/api_contract.json`；禁止前后端各自解释默认值。
3. 未知枚举、缺失必填、悬空引用、重复 ID、越界路径、哈希不匹配必须拒绝并返回上述错误码，不得降级为告警后继续。
4. 兼容读取旧快照时按其记录的 `schema_version` 校验；不能静默用新规则重写旧对象。

## 6. 修订记录

| 日期 | 版本 | 变更 |
| --- | --- | --- |
| 2026-12-30 | 1.0.0-draft | 初版字段级契约评议稿 |
| 2026-12-30 | 1.0.0-draft.2 | 对齐 EES/QAC §7.3：增加 `risk_tier`，把 `is_blocking` 改为按具体门禁实例求值，明确独立 QA 仅指定风险门否决；未改代码 |

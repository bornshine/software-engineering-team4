# 检验规则语义修复任务书（2026-12-22，交 DSH 主导落地）

> 适用分支：`new-SE`（基线 `0d86b49`）
> 目标：在不推翻现有 15～30 分钟快速出小游戏 Demo 架构、零破坏既有 `v1.2` handoff / `acceptance-basis/v3` / 118+ 测试模块的前提下，彻底修好当前致命的**检验规则语义分裂与打架问题**；同时把接口边界留干净，确保不与后续的**多轮迭代延展、强实时物理手感游戏、开源插件扩展**相斥。

---

## 一、先说分工结论：为什么这批改动不能按 L1 / L2 / L3 拆给不同人

1. **L1 讨论层（`deliberation/`）本次完全不动**：零改 `handoff v1.2` 字段结构，L1 同学无需介入。
2. **T1～T4 不能按“L2 改一半、L3 改一半”拆给两个人**：
   - 这 4 项的核心全部落在共享底座 `se_contracts/`，并且必须同时对齐引擎模板（`plugins/engines/`）、L2 契约与 QA（`se_contracts/level2_qa.py` / `acceptance_contract.py` / `contract_checks.py`）、L3 联调与局部修复（`execution_plane/integ_runtime.py` / `repair.py` / `service.py`）。
   - 拆给不同人改必然出现状态名、字段名、求值顺序或报错结构两边对不上，反而多花联调返工时间。
3. **推荐执行方式**：
   - **由 DSH 一人主导按 T1 → T2 → T3 → T4 → T5 顺序贯通闭环**（每项可单独提交，逐项绿测推进）；
   - 如确需并行，**仅 T5**（G2 重发布保留 `seam_contract` + L3 注入 `seam_build_smoke_runner`）与 T1～T4 文件冲突极小，可拆出并行，最后合并跑统一门禁。

---

## 二、硬性边界与不越界约束

1. **当前聚焦**：单轮 15～30 分钟快速出可玩小游戏 Demo，优先保证**语义单一、收敛快、少返工、低成本**。
2. **本次明确不做（留待后续阶段）**：
   - 不开发新的物理引擎底座与 `realtime_code` 完整运行时；
   - 不开发新的插件商店/热加载 UI；
   - 不改动 `deliberation/` 及 `handoff v1.2` 外层 schema；
   - 不读取或改动 `orchestrator_runtime.yaml` 密钥；
   - **不动 `AGENTS.md §8.1` 的既有 1 红**（`tests/test_new_se_execution_contract.py:138` 缺回执补发死锁），该问题独立裁决，本次严格隔离。
3. **不与未来相斥的三条接口底线（写代码时必须守住）**：
   - 共享规则运行时对外统一暴露 `createRuntime(spec, params)` + `step(state, action, dt_ms = 0)`（`dt_ms` 可选默认 `0`），以后接入强实时物理或多轮增量叠加系统时，调用签名零重构；
   - 检验规则匹配器改造成**可注册表**而非硬编码 `if/elif`（以后开源加 `plugins/verifiers/` 直接注册）；
   - 所有新增字段（如 `eval_mode`、`verdict_owner`、`target_files`、`data-game-phase`）全部**向后兼容缺省值**，不破坏旧夹具、旧计划、旧已发布批次。

---

## 三、具体需求清单（T1 ～ T5）

### T1：抽出平台共享规则运行时，消灭“回放一套、真游戏一套”

**要解决的实证问题**（见 `AGENTS.md §8.4`、`12_21_API测试报告_8814cdf.md`）：
- 当前回放跑的是 `se_contracts/templates/scenario_replay.mjs`（和 Godot `REPLAY_TEMPLATE`），而 `INTEG-RUNTIME` 生成的 `runtime_core.js` / `main.gd` 自己重写了一套 `transitionMatchesState`；12/21 真跑实证 `runtime_core.js` 漏了 `{lt:3}` 算子，导致 **9 个批准场景回放全绿，但真游戏里该规则永不触发**。

**具体改动要求**：
1. **新增平台共享规则运行时模板（单一事实源）**：
   - 新增 `se_contracts/templates/rule_runtime.mjs`：抽出 `canonInput`、`whenStateConditionMatches`、`applyTransitions`、`createRuntime(spec, params = {})`（提供 `init(overrideState)` 与 `step(state, action, dtMs = 0)`）；
   - `se_contracts/templates/scenario_replay.mjs` 改为直接复用 `rule_runtime.mjs` 的求值核心（或当回放脚本被单独落盘在 `game/tools/` 时同步落盘 `game/src/platform/rule_runtime.mjs` 并按相对路径导入，确保独立 CLI 调用和浏览器 ESM 加载零报错）；
   - 同步在 `se_contracts/harness_bootstrap.py`、`se_contracts/scenario_runner.py`（`refresh_authoritative_replay_harness` / `stage_authoritative_replay_harness`）与 `plugins/engines/html5-web/plugin.py`（`inject_harness` 及兜底模板）将 `game/src/platform/rule_runtime.mjs` 纳入平台受管注入文件；
   - Godot 侧（`plugins/engines/godot4-2d/plugin.py`）：将 `REPLAY_TEMPLATE` 中的规则求值核心抽为共享 `game/tools/rule_runtime.gd`（提供同名 `create_runtime` / `step(state, action, dt_ms := 0.0)`），`scenario_replay.gd` 与主工程脚本共用同一份实现。
2. **收紧 `INTEG-RUNTIME` 契约与静态门**：
   - 更新 `execution_plane/integ_runtime.py` 的 `PRODUCE_RULES` / `integ_produce_rules()` 与 `FORBIDDEN_PATHS`（将 `game/src/platform/` 纳入平台受管禁写面，只读消费）；
   - 明确要求联调核心直接 `import` 平台共享 `rule_runtime` 执行 `*_system.json` 规则，不再手写 `when_state` 算子匹配器；
   - 在 `integ_runtime.py::static_violations()` 中增加对“有 SYS 声明但联调运行时代码未引用共享 `rule_runtime`”的静态检查（注意：仅当 `declarations` 非空且候选包含运行时核心文件时启用；兼容无 SYS 项目的 `declarations=[]` 与历史仅测路径的旧单测）。

**验收标准**：
- Node 与浏览器环境下 `game/tools/scenario_replay.mjs` 和游戏运行时均能无报错导入并使用同一份 `rule_runtime.mjs`；
- 构造含 `{lt:3}`、`{gte:1}`、`{in:[...]}`、`clamp`、`frame_policy` 的系统声明，回放与真实核心 `step()` 输出完全一致；
- `tests/test_replay_semantics_consistency.py` 及既有 `integ_runtime` 测试全过。

---

### T2：为 `transitions` 增加可选两阶段求值（消除规则顺序写反与分档级联穿透）

**要解决的实证问题**（见 `se_contracts/level1.py:54-90`、`12_21_API测试报告_8814cdf.md`）：
- 当前 `applyTransitions` 对同一动作按数组顺序原地修改 `state`：分档赋值会同动作内 `1->2->3->4` 级联穿透（被迫靠 `find_cascade_ladder_rules` 补丁拦），且“增量 +1”和“达阈值溢出”两条规则写反顺序就会触发错位（12/21 真跑 `SYS-001` 连续两版写反顺序撞收敛硬闸）。

**具体改动要求**：
1. **三端同步支持可选顶层字段 `eval_mode`**（Python `se_contracts/scenario_runner.py::_apply_generic_transition_rules`、HTML `rule_runtime.mjs`、Godot `rule_runtime.gd`）：
   - `eval_mode` 缺省或为 `"sequential"`：保持原语义，**100% 向后兼容所有历史项目与旧夹具**；
   - `eval_mode: "staged"`（两阶段求值）：
     - **阶段 1（输入/事件匹配阶段）**：仅评估 `phase != "post"` 且带有 `on_input` 或 `on_event` 的规则；所有 `when_state` 条件均基于**本动作开始前的状态快照 `snapshot`** 求值（避免分档赋值互相穿透），匹配命中的 `set_state` 顺序合入新状态（同一键多条增量可累加），`emit_events` 记入本帧事件；
     - **阶段 2（后置/阈值/终局结算阶段）**：阶段 1 完成后，基于更新后的状态统一评估 `phase == "post"` 或（`on_input` 与 `on_event` 均为空的）阈值/不变量触发规则；仍受同一 `frame_policy` 压制规则约束。
2. **SYS 生产提示词更新**：
   - 在 `se_contracts/context.py` / `execution_plane/service.py` 的新 SYS 生产提示中推荐使用 `eval_mode: "staged"`，将输入推进规则与 `phase: "post"` 溢出/终局规则分开写，从根源避免顺序写反与分档级联；
   - 保留 `find_cascade_ladder_rules` 对旧 `sequential` 模式系统的兜底检查；当系统声明 `eval_mode == "staged"` 时不再对合法分档规则误报。

**验收标准**：
- 在 `fixtures/replay_semantics/fixtures.json` 新增至少 2 组跨引擎夹具：
  1. `staged` 模式下，分档赋值（`1->2` 与 `2->3` 并存）单次动作只推进一档，不级联穿透；
  2. `staged` 模式下，“增量 +1”与“`phase: post` 达阈值溢出”无论在 `transitions` 数组中谁在前谁在后，结果完全一致；
  3. 缺省 `eval_mode`（`sequential`）历史 9 个夹具结果零变化。
- `tests/test_replay_semantics_consistency.py` 中 Python / mjs 全过、Godot 模板静态断言（及有 CLI 时的运行用例）同步覆盖。

---

### T3：统一入口契约（`real-entry/v1`）状态语义并前移到联调静态门

**要解决的实证问题**（见 `AGENTS.md §8.3`、`12_21_API测试报告_8814cdf.md §5.2`）：
- `se_contracts/entry_contract.py` 中 `is_legal_entry_state()` 允许 `:后缀`（如 `playing:day1`），但 `default_html_cases()` 精确断言 `before="playing"` / `after="won"`，契约自相矛盾；
- `check_html_entry_contract` / `check_godot_entry_contract` 仅在 QA-FINAL 才调用，导致 INTEG v3/v4 一路过筛选和合流，拖到 QA-FINAL 才连打回 3 轮。

**具体改动要求**：
1. **统一 `se_contracts/entry_contract.py` 状态语义**：
   - 新增精确状态常量/属性约定：新产物 `data-game-state`（HTML）与 `se_state`（Godot）只允许精确取 `ready / playing / paused / won / lost`（禁止拼 `:后缀`）；业务阶段（如 `day1`、`night`）统一另写 `data-game-phase`（HTML）或 `se_phase`（Godot）；
   - `is_legal_entry_state(value, *, allow_suffix: bool = True)` 保留默认 `allow_suffix=True` 向后兼容历史测试与旧产物；`check_html_entry_contract(..., strict_exact_state: bool = False)` / `check_godot_entry_contract(..., strict_exact_state: bool = False)` 新增可选严格开关（在联调新产物静态门开启 `strict_exact_state=True`，拒绝给初始/终局状态拼 `:后缀`）；
   - 更新 `html_entry_contract_prompt()` 与 `godot_entry_contract_prompt()`，删掉“可带 :后缀如 playing:1”的冲突表述，统一为精确 5 值 + `data-game-phase` / `se_phase`；
   - 增加轻量静态防作弊检查（`check_html_entry_contract` 可选告警/严格拦截）：检测 `game-start` 点击处理里“未读取任何游戏状态/未调用核心逻辑、直接硬写 `dataset.gameState = 'won'`”的明显空壳造假。
2. **前移入口预检到联调与 L2-4 契约门**：
   - 在 `execution_plane/integ_runtime.py::static_violations()` 中，当候选包含入口文件（HTML 含 `game/index.html` 且有 `text`、Godot 含 `game/src/main.gd` 且有 `text`）时，调用 `check_html_entry_contract` / `check_godot_entry_contract`（仅对带文本的联调提交触发，避免破坏现有只传路径列表的旧单测）；
   - 在 `se_contracts/level2_qa.py::evaluate_l2_contract_grounding()` 的 `is_runtime` 分支同步暴露入口契约违规；
   - 在 `integ_runtime.py` 的 `integ_acceptance_criteria()` 中正式纳入真实入口契约条款（不再只在提示词里提、AC 里缺席）。
   - **为以后留口子**：`default_html_cases()` 保持 `steps: [...]` 列表协议不变，未来扩展多步真操作或赢/输双终局直接往 `steps` 追加步骤。

**验收标准**：
- 缺 `data-testid="game-start"` / 缺 `won/lost` / 把 `playing:day1` 写入 `data-game-state` 的 INTEG 包，在 L3 `INTEG.RUNTIME.STATIC.v1` 和 L2-4 `evaluate_l2_contract_grounding` 即被直接拦截，不等到 QA-FINAL；
- 既有 `tests/test_entry_contract.py`（或相关入口测试）、`test_single_chain_release_e2e.py`、`test_l3_release_hard_gate.py` 回归全绿。

---

### T4：切清确定性门与 L2 QA 裁决权 + 匹配器可注册化 + `SYS.L1` 结构化定位

**要解决的实证问题**（见 `se_contracts/acceptance_contract.py:29-56`、`se_contracts/level2_qa.py:1286-1665`、`execution_plane/repair.py:312-360`、`AGENTS.md §8.5`）：
- L2 编译条款把 13 条中文正则写死在 `_CHECK_HINTS`，以后无法扩展新校验器；
- 已通过确定性门/批准回放的条款仍交由 L2 QA 自由挑口径毛病，被迫用 400 行中文正则 `_refute_sys_contract_claim` 事后打地鼠；
- `SYS.L1.v1` 失败报错文本不含文件路径，导致 `execution_plane/repair.py::localize_repair_scope` 返回 `not_localized`，R-03 无法局部修复、频繁整包重写撞硬闸。

**具体改动要求**：
1. **检验匹配器可注册化（`se_contracts/acceptance_contract.py`）**：
   - 保留现有 `_CHECK_HINTS` 作为内置默认规则，但抽成注册接口：
     - `register_check_matcher(task_kind: str, check_id: str, matcher, *, priority: int = 100)`
     - `list_check_matchers(task_kind: Optional[str] = None)`
   - `resolve_check_id(task_kind, statement)` 改为遍历注册表（未来开源接 `plugins/verifiers/` 时直接调用注册接口，零改 `acceptance_contract.py` 核心代码）；
   - 编译产出的每条 `acceptance_item` 新增明确归属字段 `verdict_owner`:
     - 绑了确定性检查 / 批准场景回放 / 有明确 `range` 的 `TARGET` 条款 → `verdict_owner = "deterministic"`；
     - `uncompiled` 或纯语义条款 → `verdict_owner = "qa_rubric"`。
   - **向后兼容**：旧契约没有 `verdict_owner` 字段时，按现有 `check_type` / `uncompiled` 推断，不破坏旧指纹/旧迁移链验证（注意：不要在旧计划未重新编译时改写旧字典字段）。
2. **切清确定性门与 L2 QA 裁决权（`se_contracts/contract_checks.py` + `se_contracts/level2_qa.py`）**：
   - 在 `build_l2_review_messages()` 组装 QA 提示词时，如果 `contract_eval` 已存在且某条 `verdict_owner == "deterministic"` 的条款已经实测 `PASS`（`deterministic=True, status="PASS"`），在给 QA 的条款列表里显式标记 `[已由确定性门验真 PASS，禁止就实现方式/口径再判 FAIL，仅允许举证明确作弊或与契约直接矛盾]`；
   - 在 `apply_contract_strength()` 中，对 `verdict_owner == "deterministic"` 且 `deterministic=True, status="PASS"` 的条款，维持确定性结果优先并清晰记录 `deterministic_overrides`；同时确保 `verdict_owner == "qa_rubric"` 的条款完全由 QA 裁决、程序不做伪覆盖；
   - 将 `_refute_sys_contract_claim` 明确收窄为“仅在无结构化确定性 verdict 的历史/无契约批次生效”的过渡兜底，不再继续向其追加新的中文关键词正则。
3. **补齐 `SYS.L1.v1` 结构化失败文件定位（`se_contracts/level1.py` + `execution_plane/repair.py` + `execution_plane/service.py`）**：
   - `se_contracts/level1.py` 在产出 `SYS.SCENARIO.REPLAY` 与 `Level1Report` 失败记录时，在 `evidence` / `details["sys_replay"]` 中显式写入 `target_files: [f"game/src/systems/{slug}/{slug}_system.json"]`（若实际工作区存在对应系统声明文件），并在 `replay_errs` 概要中带出该相对路径；
   - `execution_plane/repair.py::localize_repair_scope()` 优先消费检查证据中的结构化 `target_files` / `evidence.target_files`（仍严格校验路径必须落在 `known_paths` 即本任务基版本写域内），无结构化字段时回退现有文本路径匹配；
   - `execution_plane/service.py` 在把 L1 失败透传给局部修复和收敛硬闸时保留结构化 `target_files`，并在日志/审计中区分 `not_localized` 与 `repair_failed`。

**验收标准**：
- 外部/测试代码可通过 `register_check_matcher` 动态注册一个自定义检查项并被 `compile_contract` 识别，不改核心源码；
- 对已通过确定性回放/数值检查的条款，QA 即使返回口径质疑也不会误杀阻断；对 `qa_rubric` 主观条款，QA 的 FAIL 绝不被静默覆盖；
- 模拟 `SYS.L1.v1` 场景失败（断言文本里不出现文件名），`localize_repair_scope` 能通过结构化 `target_files` 精准授权 `game/src/systems/sys-001/sys-001_system.json`，不再返回 `not_localized`。

---

### T5：修复 G2 重发布丢 `seam_contract` 的 fail-open（并补齐 L3 `seam_build_smoke_runner`）

**要解决的实证问题**（见 `AGENTS.md §8.2`、`12_21_API测试报告_8814cdf.md §5.1`）：
- `orchestrator/engine.py:947-958` 初始发布写入了 `seam_contract`/`seam_checkpoints`/`trusted_seam_runner_digests`，但 `engine.py:3387-3411` 的 G2 `_approve_scenarios` 重发布未传这些参数，导致冻结后的 `acceptance_basis` 丢失全部接缝字段、L3 `total_seam_receipts=0` 全链 fail-open；
- `execution_plane/server.py:442-455` 构造 `TotalMerger` 未传 `seam_build_smoke_runner`。

**具体改动要求**：
1. **`orchestrator/engine.py::_approve_scenarios`（约 L3387-L3415）**：
   - 从 `old_plan` 或 `state["seam_acceptance_contract"]`（或若开启 `new_project_basis_version == GOVERNED_BASIS_SCHEMA_VERSION` 且尚未编译则按 `compile_acceptance_contract` 编译）恢复 `seam_contract`、`seam_checkpoints`、`trusted_seam_runner_digests`；
   - 在调用 `publish_plan(...)` 时将其一并传入，确保 G2 冻结后的 `published_plan["acceptance"]["acceptance_basis"]` 完整保留 `seam_contract`、`seam_checkpoints`、`trusted_seam_runner_digests`；
   - 保持对“未启用接缝治理的历史项目”零影响（`old_plan` 与配置均无 seam 时不强行注入）。
2. **`execution_plane/server.py::_build_total_merger`（约 L442-L455）**：
   - 构造 `TotalMerger` 时注入真实的 `seam_build_smoke_runner`（复用已有 build/smoke 执行器），使 `SEAM.BUILD_AND_ENTRY_STATIC` 不再跳过 build_smoke。
3. **补齐 G2 整链回归测试**：
   - 新增端到端单元测试覆盖 `初始 publish_plan → G2 _approve_scenarios 重发布 → 校验冻结 basis 仍含 seam_contract/seam_checkpoints/trusted_seam_runner_digests → L3 TotalMerger 产出非空 total_seam_receipts`，防止再次 fail-open。

---

## 四、统一验收门禁（DoD）

完成 T1～T5 后，按以下清单逐项验证（汇报时明确区分单测/桩证据与真实 API 证据）：

1. **定向回归**：
   - `python -m unittest tests.test_replay_semantics_consistency tests.test_contract_execution tests.test_acceptance_contract_v3 tests.test_a0a_seam_governance tests.test_a0b_replay_and_cr_v2 tests.test_a1_asset_delta_and_matrix tests.test_a2_localizer_migration_ui tests.test_l2_qa_contract_gate tests.test_qa_grounding -v` 全过；
   - 本次新增单测（共享 `rule_runtime`、两阶段 `staged` 夹具、入口门前移与精确状态、匹配器注册表与 `verdict_owner`、`SYS.L1` 结构化定位、G2 保留 `seam_contract` 整链）全过。
2. **前端与全量门禁**：
   - `node tests/ui_truth_frontend.test.mjs`、`node tests/test_arch_viz_frontend.mjs` 全过；
   - `python tools/test_gate.py full --jobs 8`：**除已知未动基线 `AGENTS.md §8.1`（`test_new_se_execution_contract.py:138`）外零失败、零错误**。
3. **文档同步**：
   - 随提交同步更新 `AGENTS.md` 第 2.1 / 第 3 / 第 8 节现状（将 §8.2、§8.3、§8.4、§8.5 标记为已修复并写清验证边界与剩余项）。
4. **后续真实 API 专项验证提示**：
   - 合并后需用**新 runtime root** 跑一轮真实 API 链路（重点观察：① `INTEG-RUNTIME` 是否复用共享 `rule_runtime` 且一次过入口门；② `total_seam_receipts > 0` 且 `XINTEG-STATIC-01` 真实触发；③ `SYS` 失败能否命中 R-03 局部修复）。

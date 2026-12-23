# 任务 5：统一三引擎回放语义（Python / HTML mjs / Godot）— 对齐说明（2026-12-21）

## 1. 语义基准

以 **Python 解释器**（`se_contracts/scenario_runner.py` 的 `_apply_generic_transition_rules`
与 `run_scenarios_replay_with_evidence` 结构校验）为语义基准。理由：

- 它同时承载 L1/L2 确定性验收与真实通道证据解析，是现有门禁与测试的主要判据；
- 其输入 ID 归一化（`_canonical_input_id`）、save/load、frame_policy、恒真判定已在
  Python 侧逐步补齐并有既有回归覆盖；
- HTML mjs 模板 `se_contracts/templates/scenario_replay.mjs` 与 Godot 模板
  `plugins/engines/godot4-2d/plugin.py` 的 `REPLAY_TEMPLATE` 向 Python 对齐。

## 2. 五处边界对齐结果

| 边界 | Python（基准） | HTML mjs 对齐后 | Godot 对齐后 | 对齐全前差异 |
|---|---|---|---|---|
| mode 缺省 | 仅规则与动作都声明非空 mode 且不等时跳过；动作未声明 mode 时规则照常匹配 | 同 Python（`rule.mode && act.mode && rule.mode !== act.mode`） | 改为 `rule_mode != "" and act_mode != "" and rule_mode != act_mode` 才跳过 | Godot 旧实现把缺失 mode 当空串比较，规则声明 mode 而动作缺省时永不触发 |
| 输入 ID 归一 | 去空白、折叠 `IN_IN_` 双前缀、`IN_SE_DRIVE`/`SE_DRIVE` → `se_drive` | 新增 `canonInput`，用于规则匹配、动作输入与声明输入校验 | 已有 `_canon_input`，用于规则匹配/动作输入/声明输入 | mjs 旧实现裸字符串相等，`IN_IN_PRESS` 与 `IN_SE_DRIVE` 无法匹配契约 ID |
| save/load | 一等动作：快照/恢复状态，不产生事件 | 已有 | 新增 `saved_states` 快照/恢复，不产生事件 | Godot 旧实现静默忽略 save/load，场景断言必然错位 |
| frame_policy | `break_priority_event` 出现时压制同帧 `suppressed_on_break` 事件 | 已有 | 新增同帧 `frame_emitted` 收集与压制 | Godot 旧实现无同帧压制，被压制事件泄漏导致 FAIL |
| 恒真/空 transitions 拦截 | 恒真三类拦截；新增：有正向期望且 `transitions=[]` 直接判失败，结构拒绝不应用规则 | 已有空心/恒真拦截 | 新增 `_scenario_tautology_reason` 与空 transitions 拦截 | Godot 旧实现空规则 + 期望等于初值可判 passed；仅注入事件回显/无 input 驱动也放行 |

## 3. 常驻跨引擎一致性测试

- 夹具：`fixtures/replay_semantics/fixtures.json`（9 个用例，覆盖上述五处边界；
  每个边界至少 1 个「对齐前失败/误放行 → 对齐后通过/拦截」对照用例）。
- 测试：`tests/test_replay_semantics_consistency.py`
  - Python（`run_scenarios_replay_with_evidence` mock 确定性通道）与 HTML mjs
    （Node 动态 import `scenario_replay.mjs` 调 `evaluateScenario`）各跑全部用例，
    verdict（`passed`/`final_state`/`emitted_events`）必须与夹具期望一致且两引擎互相一致；
  - Godot：模板中五处边界规则做静态存在性断言；若本机存在 Godot CLI（`GODOT_BIN` 或
    `godot`/`godot4` 在 PATH），同一批夹具以临时工程无头执行 `REPLAY_TEMPLATE` 并与
    Python/mjs 对比；本机无 Godot CLI 时该运行用例 `skipped`（夹具与运行代码已落地，
    **不等于 Godot 运行已复验**，须在有 Godot 4 的机器上补跑）。

## 4. Godot 发布入口验证强度差异

- HTML 真实入口（`execution_plane/html_release_entry.py`）：启动真实 Chromium/Edge，
  通过 DevTools Protocol 在页面上对真实选择器执行**指针点击**，再从页面 DOM 读取契约
  状态属性并校验状态转移（`playing → won`），属于「真实浏览器指针点击 + 真实 DOM 观测」。
- Godot 真实入口（`execution_plane/godot_release_entry.py`）：无头导入工程、运行主场景，
  由测试脚本按审批用例**直接调用**根节点 `se_drive(action)` 方法并读取 `se_state`。
  它验证了 GDScript 真实运行与入口契约面，但**没有注入真实 InputEvent / 操作系统输入事件**，
  与 HTML 点击存在强度差异。
- 标注方式：发布证据新增 `verification_strength` 字段
  （HTML：`REAL_BROWSER_POINTER_CLICK_OBSERVED_STATE`；Godot：`HEADLESS_DIRECT_SE_DRIVE_CALL`），
  定义在 `execution_plane/release_evidence.py` 的 `ENTRY_VERIFICATION_STRENGTH`，由
  `total_merger.py` 写入 release evidence；`verify_entry_evidence` 校验若存在该字段必须与引擎匹配。
  后续若在 Godot 侧补齐 `InputEvent` 注入路径，再升级该强度等级并同步本节。

## 5. 验证边界与未完成项

- 本次在本机实际运行：Python 解释器与 HTML mjs 模板（Node v24）覆盖全部 9 个夹具通过。
- 本机无 Godot 4 CLI：Godot 回放模板已修改并通过静态边界断言，但 Godot 无头运行未在本机复验；
  需要在安装 Godot 4.x 的环境执行 `python -m unittest tests.test_replay_semantics_consistency -v`
  确认该用例由 skipped 转为 passed。
- Godot 侧 `InputEvent` 注入路径未实现（现以发布证据强度等级标注差异）。

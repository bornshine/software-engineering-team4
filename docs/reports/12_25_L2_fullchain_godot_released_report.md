# 2026-12-25 · Godot 4 全链路真实 API `RELEASED` 实测报告（`v3 + XINTEG-STATIC-01` + 统一动态模型池）

> **结论**：**L2 全链路真实 API Godot 4.7.2 达成 `RELEASED`（`release/v1.0.0`）**。  
> 本次实测首次在开启 **`acceptance-basis/v3` + 可执行跨模块接缝硬门 `XINTEG-STATIC-01` + R-02 垂直切片闸门 + 统一 `--model-claims` 动态跨厂商模型池** 的前提下，将 `one-click-door-godot` 全部 **9/9 必需组** 推进至 `MERGED / MILESTONE_ACTIVE`，通过 `XINTEG-STATIC-01` 全部 3 项真实接缝检查、`QA-FINAL`（`verification_mode=real`, `release_eligible=true`）与本机 Godot 4.7.2 真实无头主场景入口验收（`playing → won`），完整 125 文件可玩工程已归档至 `release/godot/2026-12-25_one-click-door-godot_v1.0.0_1ff7725/`。

---

## 1. 运行基线与输入证据

| 项 | 实证值 |
|---|---|
| **代码基线** | `origin/new-SE@1ff7725`（从 `d2b40ee` 启动，途中发现并修复 8 个真实 API 根因提交 `d2b40ee..1ff7725`） |
| **执行引擎** | `godot4-2d` · 本机 `Godot_v4.7.2-stable_win64_console.exe`（`4.7.2.stable.official.ed1daf0bf`） |
| **隔离运行目录** | `%TEMP%\se_fullchain_d2b40ee\run`（完全隔离，不污染仓库运行态） |
| **L1 冻结 Handoff** | `one-click-door-godot/v1.0.0` · `handoff_sha256: 2a8b8865e0ac20dfa34ba517f9326fb74ce50ea6443fd6e64702231e83750fc8` |
| **L2 架构师与计划** | `ROLE_DAG_ARCHITECT = gemini-helium-high` (`agy-cli`, `llm_repaired`, `fallback_reason=None`) · `plan_sha256: a2b2cff4a1709bf93b13453aa17df6005fdfa88af4229272960ba65dc5b8d01b` · 9 组 · `pilot=True` |
| **G2 验收依据与场景** | `acceptance-basis/v3` (`65c859206b486652…`, 74 条编译验收项, 0 次 CCR) · `scenarios_sha256: 88391b7e63633d7b…` (`claude-sonnet-5-5-high` 编写, 0 空步场景) |
| **动态跨厂商模型池** | 全程经 `--model-claims` 注入（0 硬编码池外模型）：生产主力 Google `gemini-helium-high` (`agy-cli`)；独立审校/QA 随额度动态切换 Anthropic `claude-sonnet-5-5-high/medium` (`agy-cli`) → 智谱 `auto/glm-5.4` + 月之暗面 `auto/kimi-k3.1-pro`（本机 Magpie 网关），始终保持生产与独立 QA 跨厂商双盲隔离 |
| **总调用与成本** | 158 次计费调用 + 38 次非计费重试（`http_429` / `timeout`），估算成本 `$12.0317` |

---

## 2. 9/9 必需组合流与激活实证

所有 9 个必需组均以 `verification_mode=real`、`verdict=TECH_ACCEPTED` 合入总工程（`upstream_mock_groups: []`）：

| 任务组 | 任务项 | 合流提交（短 SHA） | 树对象（短 SHA） | 合流核验项数 | 状态 |
|---|---|---|---|---:|---|
| `TG-BOOTSTRAP-TECH` | `TECH-001` | `822a346d4252` | `d294d5921384` | 8 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-M01` | `SYS-001` | `6e93a901d41d` | `9d5b6b9de4c7` | 17 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-M04` | `SYS-002` | `a39d8d143b68` | `f9c18b830ce0` | 13 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-M02` | `ART-COMMON-001`, `AUD-COMMON-001` | `ba9ba1b00014` | `05e217586974` | 13 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-M03` | `NAR-COPY-GUIDE`, `NAR-COPY-SCN-001`, `NAR-SCN-001` | `527fb780054e` | `ada4bfbe4b70` | 9 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-M05` | `AUD-CMN-001`, `AUDIO-SCN001` | `369dbaebdbe2` | `c84313867d21` | 12 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-M07` | `COM-ART-001`, `COM-ART-002` | `e4b4bad2b076` | `b5da7a10669d` | 12 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-M06` | `SYS-003`, `ART-SCN001` | `08ba6c09198b` | `202b81320cdd` | 12 | `MERGED` / `MILESTONE_ACTIVE` |
| `TG-INTEG-RUNTIME` | `INTEG-RUNTIME` | `4431e83b6b30` | `228f5cec74ad` | 9 | `MERGED` / `MILESTONE_ACTIVE` |

---

## 3. 接缝硬门（`XINTEG-STATIC-01`）、`QA-FINAL` 与实机验证

### 3.1 `total_seam_receipts`（跨模块接缝硬门）
- **检查点**：`XINTEG-STATIC-01`（触发组覆盖全部 9 组）
- **基线提交**：`4431e83b6b30dc6863337fa2e7eff88a050cf340`（`head_tree: 228f5cec74ad06b384ff7ca395ccbc0cf00bbaa2`）
- **结果**：`status = PASS`，`verdict = PASS`
  - `SEAM.CONTRACT.SYMBOL_CLOSURE`：`PASS`（`REAL`）
  - `SEAM.BUILD_AND_ENTRY_STATIC`：`PASS`（`REAL`）
  - `SEAM.ASSET.INDEX_BINDING`：`PASS`（`REAL`）

### 3.2 `QA-FINAL`（`qa_final_report/v2`）与发布标签
- `verification_mode: real` · `passed: True` · `release_eligible: True` · `verdict: PASS` · `release_blockers: []`
- `INTEG.BUILD.SMOKE`：`PASS`（`REAL`，`build exit=0` 且无 GDScript `SCRIPT ERROR/Parse Error`，`smoke exit=0`）
- 独立 QA 终审：`l2_qa_executed: True`，`reviewer_model: glm-5.4`，审阅 204 份证据文件，判 `PASS`
- 真实 Godot 4.7.2 入口硬门：`entry: game/project.godot`、`entry_result: PASS`、`verification_strength: HEADLESS_DIRECT_SE_DRIVE_CALL`、`steps: [{'case': 'outcome', 'outcome': 'win', 'step': 'finish'}]`
- 发布标签：`release/v1.0.0` → `4431e83b6b30dc6863337fa2e7eff88a050cf340`

### 3.3 归档成品独立复跑实证
- 已将隔离总工程 `game/`（剥离 `.godot/` 缓存）归档至 `release/godot/2026-12-25_one-click-door-godot_v1.0.0_1ff7725/game`（**125 文件，1,874.3 KB**）。
- 本机 Godot 4.7.2 直接运行产物内集成测试 `res://tests/integration/runtime_integration.gd`：`rc=0`，输出 `PASS: runtime_integration completed with 0 failures`（0 错误）。
- 本机 Godot 4.7.2 直接对归档目录执行 `execution_plane.godot_release_entry.run_godot_entry`：返回 `[{'case': 'finish', 'step': 'finish-step', 'outcome': 'win'}]`。

---

## 4. 本轮实跑定位并修复的真实系统缺陷（`d2b40ee..1ff7725`，未放宽任何门禁）

| Commit | 实跑暴露现象 | 根因与修复 |
|---|---|---|
| `d2b40ee` | `TG-M04`（`SYS-002`）回放必败触发收敛硬闸 | G2 场景作者产出 `steps: []` 却断言状态变化/事件触发的不可满足场景；在 Python/Node/Godot 回放器与策略校验全栈拦截空步场景，同时隔离 `CliArchitectClient` `cwd` |
| `c7f0b46` | 切片通过后扩面组被 `EC-PILOT-XINTEG` 死锁 | `executable_xinteg_enabled=True` + `pilot_gate=auto` 下架构级 `XINTEG-*` 未从已审计的 `delegated_receipt`（含 `V6.XINTEG.<nid>.*` `PASS`）投影；已补全安全投影（同时严禁编译接缝 `XINTEG-STATIC-01` 绕过接缝审计） |
| `4bbdcf3` | Windows 下 Godot 验后清理偶发 `[WinError 145]` | `total_verify.py` / `total_merger.py` / `godot_release_entry.py` 临时目录补充 `ignore_cleanup_errors=True` |
| `f6960e6` | `TG-M02`/`M05` 触发 `GIT_ERROR: Filename too long`；`TG-M03` 触发 `NAR-SCN-001 insufficient_criteria` | `git add -A` 前剥离 `.godot/` 缓存并启用 `core.longpaths=true`；为 L1 空 AC 桩任务从同路径同工种需求与全局约束接地合成可审 AC（不放宽 `level2_qa` 门禁） |
| `1e19fd5` | `ART-SCN001` 升级档注入池外硬编码 `qwen4-max` / `deepseek-v4.1-flash` | `run_fullchain_godot.py` 在 `--model-claims` 模式下将 `fallback_model` 与 `escalation` 严格限制在池内模型 |
| `80ab953` | `TG-INTEG-RUNTIME` 8 次卡死于 `缺终局状态 won/lost` 死循环 | 静态门禁写字面量 `won` 却未向 `check_godot_entry_contract` 传入总工程 `*_system.json` 原文，且 `_se_state_derived_from_shared` 不识别 `runtime_core.get_se_state()` 等跨模块 getter / 局部变量派生；现注入已合入声明原文并支持有界 4 跳派生分析（反作弊负测全覆盖） |
| `283875d` | `TG-INTEG-RUNTIME` 通过 L3 却被 L2 `evaluate_l2_contract_grounding` 以同一原因误拒 | 补齐全仓最后一处漏传 `existing_declaration_texts` 的 `static_violations` 调用点（`se_contracts/level2_qa.py`） |
| `aa0fb6b` | `INTEG-RUNTIME` v10 含 GDScript `Parse Error` 却因 Godot `--editor --quit` 返回 exit 0 绕过 `INTEG.BUILD.SMOKE` | **加固门禁**：`se_contracts/integration_workspace.py` 对 Godot 命令额外扫描 `SCRIPT ERROR / Parse Error / Failed to load script`；`integ_runtime.py` 明示并静态拦截非法静态调用 `RuleRuntime.create_runtime(...)`（须改为 `RuleRuntime.new().create_runtime(...)`） |
| `1ff7725` | `TG-INTEG-RUNTIME` 触发 `INTEG.RUNTIME.STATIC` 后被脚本误裁为 `merge_itself` 并报不可动退出 | 修复 `run_fullchain_godot.py` 将 `TG-INTEG-RUNTIME` 的 `INTEG.*` 失败路由到 `scope="item"` 返工，并修正 `group_snapshot_actionable` 对未打包全 `APPROVED` 组的判定 |

---

## 5. 诚实边界与后续事项

1. **已严格实证**：
   - 本次 `RELEASED` 100% 由真实 API 与真实本机 Godot 4.7.2 无头引擎完成，0 mock 组，首次同时通过 `acceptance-basis/v3`、`XINTEG-STATIC-01`（全部 3 项 `REAL PASS`）、9/9 必需组合流、独立 `QA-FINAL` 与真实入口终局断言（`playing → won`）。
2. **明确边界**：
   - 途中因发现并修复上述 8 处系统缺陷及外部通道额度切换，多次在同一隔离运行目录断点续跑收敛，**尚未证明「从零一键无人值守单次跑完」**；
   - 自动化运行脚本使用了 `operator_auto_approval` 与 `--allow-operator-reopen`（审计已明记，未冒充人工）；
   - 本机图形窗口人工目视游玩体验（按键手感/画面布局/音频主观观感）尚未由人工打开 Godot 4.7.2 GUI 逐项体验，建议成员按 `RELEASE_INFO.md` 命令直接打开 `game/project.godot` 试玩验收。
3. **后续优先级**：
   - 清理产品通用性残留（支持用户原生配置任意厂商/Gemini/Anthropic/OpenAI 端点、打开 `ModelPoolStore` 通用发现开关、清理失效硬编码默认模型）；
   - 按原定分期推进 Batch 3（`execution_plane/service.py` / `total_merger.py` 拆分）与 Batch 4（`orchestrator/engine.py` / `descoping.py` 拆分）；
   - 在清理后的冻结基线上择机复跑一次「从零到 `RELEASED`」纯净复验。

# Godot 4 真实 API 全链路发布成品：`one-click-door-godot` (`v1.0.0`，`v3 + XINTEG-STATIC-01`)

## 发布元数据

| 字段 | 值 |
|---|---|
| **项目 ID / 规格版本** | `one-click-door-godot` / `v1.0.0` |
| **目标引擎** | `godot4-2d`（本机 Godot `4.7.2.stable.official.ed1daf0bf` 控制台无头引擎实跑） |
| **系统基线 Commit** | `origin/new-SE@1ff7725`（全链修复链 `d2b40ee..1ff7725`，2026-12-25） |
| **隔离总工程 Tag / Commit** | `release/v1.0.0` → `4431e83b6b30dc6863337fa2e7eff88a050cf340`（`head_tree: 228f5cec74ad06b384ff7ca395ccbc0cf00bbaa2`） |
| **验收依据** | `acceptance-basis/v3`（`65c859206b486652…`，74 条编译验收项，0 次 CCR 调标） |
| **L1 冻结 Handoff** | `2a8b8865e0ac20df`（纯真实 API L1 冻结） |
| **L2 发布计划** | `a2b2cff4a1709bf9`（纯 LLM 架构师 `gemini-helium-high` via `agy-cli`，`llm_repaired`，`fallback_reason=None`，9 组含 `pilot=True`） |
| **G2 冻结场景清单** | `88391b7e63633d7b`（纯真实 API `claude-sonnet-5-5-high` 编写，0 空步场景） |
| **最终状态** | **L3 总合流 `RELEASED`（9/9 必需组 `MERGED` + `XINTEG-STATIC-01` 接缝硬门 `PASS` + `QA-FINAL` `PASS`）** |
| **真实调用与成本** | 158 次计费调用 / 38 次非计费重试（`http_429`/`timeout`），估算成本 `$12.0317` |
| **详细工程报告** | `docs/reports/12_25_L2_fullchain_godot_released_report.md` |

## 实证核验摘要

1. **9/9 必需组全部真 API 合流与激活（`verification_mode=real`，`upstream_mock_groups=[]`）**：
   - `TG-BOOTSTRAP-TECH`（`TECH-001`）、`TG-M01`（`SYS-001`）、`TG-M02`（`ART-COMMON-001`, `AUD-COMMON-001`）、`TG-M03`（`NAR-COPY-GUIDE`, `NAR-COPY-SCN-001`, `NAR-SCN-001`）、`TG-M04`（`SYS-002`）、`TG-M05`（`AUD-CMN-001`, `AUDIO-SCN001`）、`TG-M06`（`SYS-003`, `ART-SCN001`）、`TG-M07`（`COM-ART-001`, `COM-ART-002`）、`TG-INTEG-RUNTIME`（`INTEG-RUNTIME`）。
2. **`XINTEG-STATIC-01` 跨模块接缝硬门实跑 `PASS`（`@4431e83b6b30`）**：
   - `SEAM.CONTRACT.SYMBOL_CLOSURE`: `PASS` (`REAL`)
   - `SEAM.BUILD_AND_ENTRY_STATIC`: `PASS` (`REAL`)
   - `SEAM.ASSET.INDEX_BINDING`: `PASS` (`REAL`)
3. **`QA-FINAL` 独立终审与真实引擎入口验收（`qa_final_report/v2`）**：
   - `verification_mode: real`、`passed: true`、`release_eligible: true`、`verdict: PASS`、`release_blockers: []`
   - 独立 QA 模型：`glm-5.4`（审阅 204 份证据文件）
   - 本机 Godot 4.7.2 无头导入 + 主场景运行 + `se_drive("finish")` 观测 `playing → won` 实测 `PASS`（归档目录直接复跑 `execution_plane/godot_release_entry.py` 同样返回 `[{'case': 'finish', 'step': 'finish-step', 'outcome': 'win'}]`）
   - 产物内集成测试 `res://tests/integration/runtime_integration.gd` 本机 Godot 4.7.2 直跑 `rc=0`（`PASS: runtime_integration completed with 0 failures`）。

## 归档内容与试玩方式

- 归档目录 `game/` 包含 **125 个文件（1,874.3 KB）**，已剥离临时 `.godot/` 编辑器缓存，涵盖 4 套 SVG 美术资源包、3 套 WAV 音频包、3 组叙事文案、3 份 SYS 规则声明、4 份自动生成资产索引、`main.tscn` / `main.gd` / `runtime_core.gd` / `feedback_resolver.gd` 与集成测试脚本。
- **打开试玩（Windows / 本机 Godot 4.7.2）**：
  1. 启动 Godot 4.7.2 编辑器，导入并打开 `game/project.godot`，按 **F5** 运行主场景；
  2. 或命令行直接拉起窗口试玩：
     ```powershell
     & "D:\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64.exe" --path "D:\software-engineering\release\godot\2026-12-25_one-click-door-godot_v1.0.0_1ff7725\game"
     ```

## 诚实边界说明
- 本批次全程使用真实 API、真实本机 Godot 4.7.2 引擎与动态 `--model-claims` 多厂商异构模型池（无任何 mock 组）；途中随真实缺陷修复（`d2b40ee..1ff7725`）与渠道限额轮换（`agy-cli` Google Gemini + Anthropic Claude → 智谱 `glm-5.4` + 月之暗面 `kimi-k3.1-pro`）多次在同一隔离运行目录续跑收敛，G2 审批与终验放行使用 `--allow-operator-reopen` / `operator_auto_approval`（审计已明记，不冒充人工签批）。

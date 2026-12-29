# 多智能体游戏生成系统（`rebuild/backend-v2` 洁净基线）

本工作区是基于 `new-SE@77fb8df` 拉出的 `rebuild/backend-v2` 分支，**保留核心需求文档与三套前端 UI，已清空旧后端与调用层**，用于在一个干净的目录树与上下文中重新设计与实现后端和 LLM/Agent 调用。

## 目录结构

- `studio_frontend/` — 统一三层工作台外壳、顶栏切换、模型中心与主题（`theme.css`）
- `deliberation_frontend/` — L1 策划构思前端
- `frontend/` — L2 制作排程 / 架构画布与 L3 执行产出 / 试玩窗 / 实时大屏前端
- `docs/` — 项目核心需求规格、三层契约、验收规范与 UI 设计规范
  - UI 视觉规范：`docs/ui_design_system.md`
  - UI 重设计方案：`docs/12_28_ui_redesign_plan.md`
  - 多厂商模型对齐规格：`docs/12_26_ui_multivendor_alignment_spec.md`
  - 三层规格与契约：`docs/deliberation_layer_spec.md`、`docs/layer1_to_orchestrator_contract.md`、`docs/orchestrator_layer_spec.md`、`docs/execution_layer_template.md`
  - 验收与引擎插件规范：`docs/execution_check_contract.md`、`docs/execution_checks.v1.yaml`、`docs/ENGINE_PLUGIN_SDK.md`

## 当前状态

- 前端 UI 与核心需求文档：已保留
- 后端服务与 LLM/Agent 调用层：**已清空，待从零设计实现**
- 原始完整仓库仍保留在 `D:\software-engineering`（分支 `new-SE`），可随时对照参考

## 后续步骤

1. 在本工作区（`D:\software-engineering-v2`）确定新后端技术栈与统一模型/Agent 调用架构
2. 按保留的 `docs/` 需求与前端 UI 契约分阶段实现后端与调用层
3. 补齐对应测试与启动入口并更新本 `README.md`

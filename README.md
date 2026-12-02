# 2D / 轻 2.5D 风格化游戏多 Agent 工作流（v5.0 架构重构）

> **当前阶段**：v5.0 全链路架构重构中 —— **第一层（讨论层 / Deliberation Plane）已升级至 v2.0（唯一双主干树 + 五方常驻版本改稿收敛制 + 写后硬规则审计）**（最新 Tag：`deliberation/v2.0-single-tree-revision-convergence`），向下游第二层编排器提供的固定输出契约 **100% 向后兼容 `v1.0 / v1.1 / v1.2`**。

> [!TIP]
> **⭐ 历史代码与文档回溯指南（重要）**
> 本仓库已清理早期原型代码与旧版草案，以轻装推进 v5.0 分层解耦架构。
> 所有历史基线——包括 **v1.0 CLI 静态分解**、**v3.0 动态编排可视化平台（`app.py` / `backend/` / `frontend/`）**、**《丝烬幽窟》2D 银河城可玩切片（`hollow_grapple/`）** 以及 **v4.0–v4.3 架构设计文档与评审意见**——均已永久完整归档在 Git 注解标签 **`archive/v4.3-pre-reset`**，随时可一键检出查阅或回滚：
>
> ```bash
> # 切换到重构前完整历史基线（只读查阅）
> git checkout archive/v4.3-pre-reset
>
> # 或按需提取单个历史文件（例如查看旧版 v4.3 架构文档）
> git show archive/v4.3-pre-reset:docs/总体架构设计-九阶段双编排器全链路架构-v4.3.md
> ```

---

## ⭐ 给第二层（编排器）开发者的快速对接入口

* **固定输出接口契约（必读）**：**[docs/layer1_to_orchestrator_contract.md](docs/layer1_to_orchestrator_contract.md)**
  * 第一层输出已完全锁死为：`manifest.json` + `MASTER_GDD.md`（附 `gdd_index.yaml`）+ **4 张工种纯需求表**（叙事 / 美术 / 音频 / 程序系统）+ 外部长期记忆（`canon_registry.yaml` / `ADR`）；
  * 彻底取消长篇“圣经”概念，保证 **100% 纯 What、零引擎/How 污染、跨表 `state_id / event_id` 全闭合**，并内置 `canonical_sha256` 与 `diff_summary.yaml` 协议，直接支持编排器自动建图、断点续跑与 DAG 增量标脏重排。

---

## 第一层：讨论层（Deliberation Plane）v2.0 设计总览

* **完整工程规范**：**[docs/deliberation_layer_spec.md](docs/deliberation_layer_spec.md)**
  * **Step 0 · 轻量定界入口**：已填 5 行极简表单 `$0` 直通；贴自然语言段落才走 1 次轻量解析（强制 `source_quote` 溯源）；只画球场边线与留白，不提前发明玩法，不预注入死考纲。
  * **Step 1 · 多支柱按序独立抽卡与硬融合**：按 `lead_pillars` 顺序（1~2 个，顺序即权重）逐柱独立抽卡、独立 `Reroll` 与独立融合 → 批量可行性 + 商业受众初筛（`$0` 销毁 `RED` 卡）→ 人类导演必选拍板（`1 主 + ≤2 副` 上限 3 张，禁全自动）→ 两两融合兼容判官（遍历 `C(N,2)`，任一对 `INCOMPATIBLE` 物理硬打回）。
  * **Step 2 · 唯一双主干游戏树骨架 + 五方常驻「版本改稿收敛制」**：全流程只建一棵树、绝不走两遍；主策唯一大脑起草 `骨架 v0`（`Root 四锁 + 共享实体字典`、`主干① SYSTEMS/*` 含 `ANCHOR/FLOW/UTILITY` 焦点分级、`主干② WORLD/*` 继承树）→ **五方常驻圆桌**（主策 + 商业/玩家 + **常驻叙事/文案（按浓度档位限幅）** + 程序 + 美术）并行提交分级修改单（`硬红线` / `体验建议` + 替代方案）→ **`$0` 代码冲突分拣**（70~80% 无冲突单点主策单步批复不开会；仅 1~3 个跨部门硬冲突进涉事 2~3 方迷你专场，走 **折中第三方案 / 支柱权重拍板 / 人类 A·B 选择题** 三条死出口）→ 主策合稿 **`骨架 v1` + `Diff` 清单**，四方只验 `Diff` 即锁死（上下文天然不爆）。
  * **Step 3 · 沿同一棵树单遍填充**：每节点独立一次性上下文强解耦，不硬编码字数；先填主干① `SYSTEMS/*`（系统牵头单遍同出规则与需求 + `system_interaction_matrix`），再填主干② `WORLD/*`（内容支柱叙事/美术牵头，按 `needs` 唤醒工种与音频，产出 3 句 `understanding_echo`），`$0` Python `Tree Reduce` 确定性归并草稿包。
  * **Step 4 · 写后硬规则审计与体验体检**：写前自由创作、写后再查——`$0` 机械硬规则（5 槽位 / 零 `TBD` / 双向 `explicit_na_refs` / 零 How 黑名单 / ID 闭合）+ 轻量体验与保真体检（首 5 分钟 ≤3 概念、张弛心流、`ANCHOR` 防 `FLAT_DESIGN`、`FLOW` 防 `OVER_DESIGNED`、`understanding_echo` 对齐与 `Canon` 防吃书、超体量点子旁路 `GOLDEN_SPARK`），仅对真缺口单节点打补丁。
  * **Step 5 · 人类导演终审交付与外部记忆写回**：首屏直看商业体验承诺 + 四工种 `understanding_echo` 对照 + `ADR` 摘要 + 置顶 `GOLDEN_SPARK` → 签字冻结 Handoff Bundle 交付 Layer 2 编排层并回写外部长期记忆。

![第一层讨论层单树与版本改稿收敛架构图（v2.0）](docs/assets/deliberation_layer_flowchart.png)

---

## 仓库核心文档与课程基线清单

| 文档路径 | 角色 / 状态 | 说明 |
| :--- | :--- | :--- |
| **[docs/layer1_to_orchestrator_contract.md](docs/layer1_to_orchestrator_contract.md)** | **已锁定契约（100% 兼容）** | 第一层 → 第二层编排器固定交接包规范、字段级 Schema（含 `focus_tier` / `tree_path` / `explicit_na_refs` / `understanding_echo` / 系统交互矩阵）与 Delta RFC 升版协议 |
| **[docs/deliberation_layer_spec.md](docs/deliberation_layer_spec.md)** | **终版规范（v2.0）** | 第一层讨论层 v2.0 工程规范：轻量定界、多支柱独立抽卡、唯一双主干树 + 五方常驻版本改稿收敛制、沿树单遍填充、写后硬规则审计与 Delta RFC |
| **[docs/assets/deliberation_layer_flowchart.png](docs/assets/deliberation_layer_flowchart.png)** | 高清架构图（2x DPI） | 第一层讨论层 v2.0 单树与版本改稿收敛架构流程图 |
| [docs/group4-process-design.pdf](docs/group4-process-design.pdf) | 课程基线 PDF（保留） | 第四组全流程软件工程过程设计基线文档 |
| [docs/multi-agent-discussion-workflow-design-v1.2.pdf](docs/multi-agent-discussion-workflow-design-v1.2.pdf) | 课程基线 PDF（保留 · 已停用） | 早期课程基线文档（仅作档案保留，v2.0 讨论架构已彻底独立重构） |

---

## 当前仓库目录结构

```text
software-engineering-team4/
├── README.md
├── .gitignore
└── docs/
    ├── deliberation_layer_spec.md                       # 第一层讨论层 v2.0 工程设计规范
    ├── layer1_to_orchestrator_contract.md               # 第一层 → 编排器固定输出契约（纯需求表规范）
    ├── assets/
    │   └── deliberation_layer_flowchart.png             # v2.0 单树与版本改稿收敛流程图（HiDPI）
    ├── group4-process-design.pdf                        # 保留：课程基线设计 PDF
    └── multi-agent-discussion-workflow-design-v1.2.pdf  # 保留：早期基线 PDF（档案留存）
```

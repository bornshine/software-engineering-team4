# 2D / 轻 2.5D 风格化游戏多 Agent 工作流（v5.0 架构重构）

> **当前阶段**：v5.0 全链路架构重构中 —— **第一层（讨论层 / Deliberation Plane）已升级至 v2.1（纯角度自由抽卡 + 唯一双主干树单遍两拍填肉 + 五方常驻语义分拣改稿收敛 + 树快照持久化）**，向下游第二层编排器提供的固定输出契约 **100% 向后兼容 `v1.0 / v1.1 / v1.2`**。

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

## 第一层：讨论层（Deliberation Plane）v2.1 设计总览与快速启动

```bash
# 一键启动讨论层「沉静牌桌」可视化工作台（离线高保真 Mock 仿真，零 API Key 直接可玩）
uv run --with "pydantic>=2.10.0" --with "PyYAML>=6.0.1" python deliberation_app.py --mock --port 8765

# 运行第一层端到端单测（含直接通过第二层 strict 严格模式契约校验与 Delta RFC 升版）
uv run --with "pydantic>=2.10.0" --with "PyYAML>=6.0.1" python -m unittest tests/test_deliberation_v2.py -v
```

* **完整工程规范**：**[docs/deliberation_layer_spec.md](docs/deliberation_layer_spec.md)**
  * **Step 0 · 轻量定界入口**：已填 5 行极简表单 `$0` 直通；贴自然语言段落才走 1 次轻量解析（强制 `source_quote` 溯源）；支持 `diverge / refine` 发散模式切换，只画球场边线与留白。
  * **Step 1 · 纯角度自由抽卡、玩法骨架绑定与硬融合**：发散与算账物理分离——1A 只喂单纯切入角度词（不塞机制模板、不提前算成本防锁死脑洞），仅卡 **「具体动作 / 博弈代价 / 反差钩子」三句玩法骨架**（`refine` 模式走 1 原意 + 2 换角度对照）→ 1B 集中算账（`$0` 销毁超体量与伪玩法 `RED` 卡，`YELLOW` 附 1 句缩水可行改法）→ 1C 人类导演对比拍板（支持本柱 Reroll 或解锁柱 1 回溯）→ 1D 两两融合三态判官（`COMPATIBLE / ADAPTABLE / INCOMPATIBLE`）。
  * **Step 2 · 唯一双主干游戏树骨架 + 五方常驻「版本改稿收敛制」**：第一主导支柱先发 3~5 句开局定调备忘防锚定 → 主策起草 `骨架 v0`（提前锁定 `Root 四锁`、`tree_path ↔ GDD-Mxx` 映射、`ST_*/EVT_*/IN_*` 符号签名表与 `onboarding_phase`）→ 五方常驻圆桌盲审交分级修改单 → **`$0` 路径血缘初聚 + 1 次轻量语义冲突归类**（堆 A 主策单步批复并可主动升级；堆 B 涉事 2~3 方迷你专场走 3 条死出口）→ 主策合稿 `骨架 v1 + Diff`（改 `Root` 附受影响子节点影响面），四方只验 Diff 锁死（`v2` 仍踩红线转人类裁决）。
  * **Step 3 · 沿同一棵树单遍填充（两拍接力 + 整表复述）**：3A 符号已锁定可真并行，仅出系统规则与跨场景通用表现 + `system_interaction_matrix`；3B 场景叶子并行且节点内实行 **“牵头方先写 5 行情绪节拍 → 其余唤醒工种并行填场景绑定需求”**（不开会、防割裂），同步产出可选 `size_hint`；3C `$0` Python `Tree Reduce` 确定性归并；3D 四工种通读各自整张表输出全局 `understanding_echo`。
  * **Step 4 · 写后硬规则审计与体验体检**：`$0` 机械检查（5 槽位 / 零 `TBD` / 双向 `explicit_na_refs` / 零 How 黑名单 / 首 5 分钟新概念 ≤3 / ID 闭合）+ 轻量体验、纯 What 抽象层、整表回述与 `Canon` 体检（超体量好点子旁路 `GOLDEN_SPARK`），单节点定向补丁设 2 轮熔断上限与签名联动检查。
  * **Step 5 · 人类导演终审交付 & 树快照/记忆写回**：终审签字后按统一 `canonical_sha256` 规范冻结交付包（含 ADR 与参考图哈希），并在 `.deliberation/` 持久化树源码快照，支撑 Delta RFC 由 `$0` 脚本自动精确生成 `diff_summary.yaml`。

![第一层讨论层单树与版本改稿收敛架构图（v2.0 基线，v2.1 完整 Mermaid 见规范文档）](docs/assets/deliberation_layer_flowchart.png)

---

## 仓库核心文档与课程基线清单

| 文档路径 | 角色 / 状态 | 说明 |
| :--- | :--- | :--- |
| **[docs/layer1_to_orchestrator_contract.md](docs/layer1_to_orchestrator_contract.md)** | **已锁定契约（v1.2 · 已闭环 Q1~Q10）** | 第一层 → 第二层编排器固定交接包规范、字段级 Schema（含 `focus_tier` / `tree_path` / `size_hint` / `understanding_echo` / `[IN_*]` 前缀与 `canonical_sha256` 算法）与 Delta RFC 升版协议 |
| **[docs/deliberation_layer_spec.md](docs/deliberation_layer_spec.md)** | **终版规范（v2.1）** | 第一层讨论层 v2.1 工程规范：纯角度自由抽卡与玩法骨架绑定、防锚定与语义分拣改稿收敛、符号前置与两拍接力单遍填肉、写后审计熔断与树快照 Delta RFC |
| **[docs/assets/deliberation_layer_flowchart.png](docs/assets/deliberation_layer_flowchart.png)** | 架构图（v2.0 基线） | 第一层讨论层单树与版本改稿收敛架构流程图（最新 v2.1 流程见 `deliberation_layer_spec.md` 内嵌 Mermaid） |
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

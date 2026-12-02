# 第一层：讨论层（Deliberation Plane）工程设计规范（v2.0）

> [!IMPORTANT]
> 本规范为 **2D / 轻 2.5D 风格化游戏多 Agent 工作流（v5.0 重构版）** 中 **第一层（讨论层）** 的 **v2.0 单树 + 版本改稿收敛版** 工程规约。相比 v1.2，本版完成了四项关键架构简化与升级，同时对第二层编排器交接契约保持 **100% 向后兼容**：
> 1. **唯一双主干树只走一遍**：不再在两个阶段重复拆解同一套系统；Step 2 起草并收敛唯一双主干骨架树，Step 3 直接沿同一棵树单遍填充规则与四工种需求；
> 2. **五方常驻圆桌 + 版本改稿收敛制**：叙事/文案正式升格为常驻第 5 席（按叙事浓度档位发言防轻剧情膨胀）；彻底淘汰“无限辩论停表”，改为 **`v0` → 结构化修改单分级 → `$0` 冲突分拣（堆 A 不开会单步批复 / 堆 B 涉事迷你专场 3 条死出口）→ 合稿 `v1` + 四方只验 `Diff` 锁死**，上下文天然不爆且必然收敛；
> 3. **Step 0 极致瘦身**：已填 5 行极简定界表单直接 `$0` 直通，仅对自然语言长段落走 1 次轻量解析；
> 4. **写后硬规则审计替代写前死考纲**：先让创作自由流淌，写完后再由 `$0` 机械硬规则 + 轻量体验心流/语义回述体检把关，只对真正缺口的单个节点定向补丁。
>
> 若你是第二层（编排器）开发者，请直接对接冻结接口文档：**[第一层 → 编排器固定输出契约（layer1_to_orchestrator_contract.md）](layer1_to_orchestrator_contract.md)**。

---

## 一、定位、边界与八条工程铁律

| 维度 | 工程铁律 |
| :--- | :--- |
| **作品体量与定位** | 面向**中小成本、风格化、高广度**的 2D / 轻 2.5D 游戏；明确拒绝写实 2A/3A 重 3D 管线，不预设底层引擎，不写死单一游戏品类。 |
| **职责纯度（只管 What，不教 How）** | 讨论层只产出**「需要什么（纯业务/内容需求与客观验收标准）」**与**「可行性确认」**；**严禁编写任何引擎绑定、类名、节点树、脚本路径或代码实现教程**。 |
| **彻底取消“圣经”概念** | 全量收口为 **1 份《核心总策划案》 + 4 张工种纯需求表（叙事/美术/音频/程序系统）**；每张纯需求表严格分为 **上栏 `global_constraints`（全局长期不变约束）+ 下栏 `stage_deliverables`（本阶段交付清单与验收标准）**。 |
| **唯一大脑 + 唯一双主干树** | 主策（Lead Designer）始终统筹全盘体验与合稿拍板，绝不按分支轮换不同 Owner 导致拼装割裂；整棵双主干游戏树从骨架到填肉只走一遍，绝不重走两遍。 |
| **五方常驻圆桌 + 版本改稿收敛** | 主策、商业/玩家视角、**叙事/文案（常驻，按浓度档位限幅）**、程序、美术五方在骨架阶段必走评审；用**「修改单分级 → 冲突分拣 → 局部解题/拍板 → `v1 Diff` 验收」**替代无休止群聊辩论。 |
| **人类审美与路线主权** | Step 1 抽卡必由人类导演亲自挑牌（禁全自动盲选）；Step 2 遇价值观/体量硬互斥时一次性打包带代价的 **A/B 选择题**由人类一键定调；Step 5 人类导演终审签字冻结。 |
| **先自由创作、写后硬规则审计** | 绝不在写前预注入十几条死考纲或标杆样板束缚创意；写完后统一过 `$0` 机械硬规则与体验/保真体检，仅对真缺口单节点打补丁。 |
| **热插拔底座 + 厂商无关外部记忆** | 所有角色通过统一 `RuntimeAdapter` 热插拔 **Direct API** 或 **原厂原生 Agent CLI**；外部长期记忆（静态词卡库、`Canon Registry`、不可变 `ADR`、既有纯需求表）全为纯文本结构化文件，跨阶段/跨节点上下文即用即毁。 |

---

## 二、完整六步执行流程图（Step 0 ~ Step 5）

![第一层讨论层单树与版本改稿收敛架构图（v2.0）](assets/deliberation_layer_flowchart.png)

<details>
<summary>展开可复制的扁平 Mermaid 源码（无嵌套子图，兼容全版本解析器）</summary>

```mermaid
flowchart TD
    UserIn["用户输入：5行极简定界表单 OR 原始灵感 / Delta RFC"]
    ExtMem["外部长期记忆层：静态词卡库 · Canon Registry · 历史 ADR · 既有纯需求表"]

    S0["Step 0 轻量定界入口：5行表单 $0 直通 OR 1次轻量解析(source_quote) + 极轻硬伤拦截"]
    S1Draw["Step 1A 按 lead_pillars 顺序逐柱跨厂商并行抽卡（5~6张 ≤220字 idea_card）"]
    S1Screen["Step 1B 批量可行性+商业受众初筛 + $0 脚本销毁 RED 卡"]
    S1Pick["Step 1C 人类导演必选拍板（1主 或 1主+≤2副，禁全自动，按柱独立 Reroll）"]
    S1Fuse["Step 1D 两两融合兼容判官（遍历 C(N,2)，任一对 INCOMPATIBLE 物理硬打回）"]

    S2Draft["Step 2A 主策唯一大脑起草唯一双主干树骨架 v0（Root四锁 + SYSTEMS焦点分级 + WORLD继承树）"]
    S2Review["Step 2B-2C 五方常驻圆桌并行独立审阅 v0（主策/商业玩家/常驻叙事/程序/美术）+ $0 代码按节点互斥分拣"]
    S2PileA["Step 2D-A 堆A 无冲突单点修改(70~80%)：不开会！主策单步批复关闭（硬红线不可无视）"]
    S2PileB["Step 2D-B 堆B 跨部门硬冲突(1~3个)：涉事2~3方+主策迷你专场（折中方案 / 支柱权重拍板 / 人类A-B选择题）"]
    S2Diff["Step 2E 主策合稿骨架 v1 + Diff 清单 → 四方只验 Diff 锁死（有新副作用仅补跑该点，最多至 v2）"]

    S3Sys["Step 3A 沿同一棵树先填主干① SYSTEMS/*（独立节点上下文 · 单遍同出规则与需求 + system_interaction_matrix）"]
    S3World["Step 3B 再填主干② WORLD/*（内容支柱叙事/美术牵头 · 挂 ST/EVT 钩子 · 按 needs 唤醒音频 · 产出 understanding_echo）"]
    S3Reduce["Step 3C $0 Python Tree Reduce（DFS 确定性归并草稿包：MASTER_GDD + gdd_index + 4张纯需求表）"]

    S4Audit["Step 4 写后硬规则审计与体验体检（$0 5槽位/零TBD/双向N-A/零How/ID闭合 + 首5分钟心流/焦点平衡/语义回述/GOLDEN_SPARK旁路）"]
    S5Review["Step 5A 人类导演终审首屏（卖点体验 + 4表 understanding_echo 对照 + ADR摘要 + 置顶 GOLDEN_SPARK）"]
    S5Freeze["Step 5B 冻结 Handoff Bundle 交付 Layer 2 编排层（契约 100% 兼容）"]
    S5Mem["Step 5C 回写外部长期记忆（Canon Registry / ADR / 复用词卡）"]

    UserIn --> S0
    ExtMem -.->|按需只读 Canon / 词卡| S0
    S0 --> S1Draw
    S1Draw --> S1Screen
    S1Screen --> S1Pick
    S1Pick -.->|按当前支柱独立 Reroll| S1Draw
    S1Pick --> S1Fuse
    S1Fuse -.->|INCOMPATIBLE 硬拒重选| S1Pick
    S1Fuse -.->|锁定柱1结论 抽柱2卡片| S1Draw
    S1Fuse --> S2Draft

    S2Draft --> S2Review
    S2Review --> S2PileA
    S2Review --> S2PileB
    S2PileA --> S2Diff
    S2PileB --> S2Diff
    S2Diff -->|骨架冻结 沿同一棵树下钻| S3Sys

    S3Sys -->|权威 ST/EVT ID 锁定| S3World
    S3World --> S3Reduce
    S3Reduce --> S4Audit
    S4Audit -.->|仅真缺口单节点定向补丁| S3Sys
    S4Audit --> S5Review
    S5Review -->|签字冻结| S5Freeze
    S5Freeze --> S5Mem
    S5Mem -.->|持久化回流| ExtMem
```

</details>

---

## 三、角色体系与热插拔 `RuntimeAdapter` 配置

### 1. 分阶段角色职责矩阵

| 适用步骤 | 角色 / 组件 | 并发与实例 | 核心职责与上下文策略 |
| :--- | :--- | :---: | :--- |
| Step 0 / 2 / 3 | **`Lead Designer`（主策 · 唯一大脑）** | 1（跨步清空会话） | Step 0（仅路径 B）提取极薄边界；Step 2 起草唯一双主干骨架 `v0`、批复堆 A 修改单、主持堆 B 折中/权衡并合稿 `v1`；统筹整部游戏体验一致性。 |
| Step 1A | **`Card Generators`（跨厂商抽卡池）** | 5~6 并发 | 注入不同深水透镜与野生突变词卡，跨厂商异构并行产出 5~6 张极简 `idea_card.yaml`。 |
| Step 1B / 1D | **`Feasibility & Fusion Judge`（可行性与融合判官）** | 1（按步隔离） | Step 1B 一次批量筛查单卡可行性与商业受众标签；Step 1D 逐对检验 `C(N,2)` 融合兼容性。 |
| Step 2（常驻圆桌） | **四位常驻评审席位**：① 商业/玩家视角、② **叙事/文案（常驻！）**、③ 程序（Tech）、④ 美术（Art） | 4 并行（盲评 `v0` / 局部进堆 B / 仅验 `Diff`） | 围绕实体骨架提交带等级与替代方案的修改单；仅在涉事冲突时进入堆 B 迷你专场；终检只验 `v1 Diff`。*(音频仅在音游/听觉核心支柱上主桌，其余留到 Step 3 按 `needs` 服务氛围。)* |
| Step 3（单遍填肉） | **四工种纯需求专家**（系统 / 叙事 / 美术 / 音频） | 按树节点按需并行（一次性私有上下文） | 沿同一棵冻结骨架树单遍填肉：主干①由系统牵头，主干②由内容支柱（叙事/美术）牵头，按 `needs` 开关唤醒（含音频）；只写 What 不写 How，同步产出 3 句 `understanding_echo`。 |
| Step 4（写后审计） | **`Experience & Fidelity Auditor`（轻量体验与保真审计）** | 1（异构独立会话） | 写后单轮体检：首 5 分钟学习负荷、紧松心流曲线、`ANCHOR/FLOW` 焦点平衡、四表 `understanding_echo` 语义对齐、叙事玩法防割裂与 `Canon` 防吃书（零挑刺下限）。 |
| Step 0 / 1 / 2 / 3 / 4 / 5 | **`Deterministic Guards`（`$0` 确定性脚本）** | 本地代码执行 | 5 行表单直通、物理销毁 `RED` 卡、冲突自动分拣（堆 A / 堆 B）、DFS `Tree Reduce`、5 槽位/零 `TBD`/双向 N/A/零 How/ID 闭合机械检查、SHA-256 冻结签名。 |

### 2. 热插拔底座配置示例（`deliberation_runtime.yaml`）

```yaml
runtime_adapters:
  lead_designer:
    adapter: cli                        # 支持 cli 或 api，零代码热替换
    runtime: claude-cli
    model: "strong-creative"
    context_policy: reset_per_step      # 跨步骤彻底清空上下文

  card_draw_pool:
    - { adapter: api, provider: "anthropic", model: "creative-a" }
    - { adapter: api, provider: "openai",    model: "creative-b" }
    - { adapter: api, provider: "google",    model: "creative-c" }

  feasibility_and_fusion_judge:
    adapter: cli
    runtime: codex-cli
    model: "strong-engineering"
    context_policy: reset_per_step

  roundtable_reviewers:                 # Step 2 五方圆桌的其余四位常驻评委
    commercial_player: { adapter: api, model: "heterogeneous-reasoning", context_policy: fresh_per_phase }
    narrative:         { adapter: api, model: "strong-writing",          context_policy: fresh_per_phase }
    tech:              { adapter: cli, runtime: codex-cli, model: "strong-engineering", context_policy: fresh_per_phase }
    art:               { adapter: api, model: "strong-visual-spec",      context_policy: fresh_per_phase }

  tree_fill_specialists:                # Step 3 节点级一次性私有上下文
    system:    { adapter: cli, runtime: codex-cli, model: "strong-spec-analyst", context_policy: fresh_per_node }
    narrative: { adapter: api, model: "strong-writing",     context_policy: fresh_per_node }
    art:       { adapter: api, model: "strong-visual-spec", context_policy: fresh_per_node }
    audio:     { adapter: api, model: "strong-audio-spec",  context_policy: fresh_per_node }

  post_write_auditor:                   # 必须与主策跨厂商异构
    adapter: api
    model: "heterogeneous-reasoning"
    context_policy: fresh

tools:
  style_reference_image:
    enabled: true                       # 可一键关闭；仅限美术全局锁/需求表
    provider: "pluggable-image-api"
    max_images: 2
```

---

## 四、六步执行细则与防越界 Schema 规范

### Step 0 · 轻量定界入口（只画球场边线与留白）

**目标**：只锁定不可违背的边界与主导支柱顺序，绝不把入口做成冗长审批，也绝不提前发明玩法或塞考纲。

1. **路径 A（已填 5 行极简表单 → `$0` 确定性直通）**：
   * 用户直接填写 5 项：① 种子设想；② `Negative` 排雷禁忌；③ 中小风格化体量 `scope_tier`（`micro_2d | indie_stylized_2d | indie_light_25d`）；④ 主导支柱序 `lead_pillars`（1~2 个，**顺序即权重**）；⑤ 可选参考/既有项目 ID。
   * 代码直接生成 `step0_boundary.yaml`，并按 `lead_pillars` 自动推算补集 `derived_pillars` 与 **`narrative_weight_tier`**（`narrative` 在 `lead_pillars` 中 → `NARRATIVE_HEAVY`；不在其中 → `LORE_LIGHT_ATMOSPHERE`）。
2. **路径 B（粘贴自然语言长段灵感 → 1 次轻量解析）**：
   * 仅调用 1 次轻量提取生成 `step0_boundary.yaml`（`additionalProperties: false`，≤ 400 字）；每条 `explicit_anchors` 强制携带 `source_quote`（原文逐字子串校验），彻底禁止 AI 脑补未说出口的玩法；未定维度显式列入 `open_slots_for_step1`。
3. **极轻硬伤拦截**：仅拦两件事——① 用户输入自身明显自相矛盾；② 明显突破中小体量（要求写实 3A 重 3D 开放大世界）。无硬伤静默放行，不没事找事。

---

### Step 1 · 多支柱按序独立抽卡与硬融合

**定位**：全层创意发散与筛选引擎。按 `lead_pillars` 顺序（1~2 柱）**逐柱独立执行抽卡、独立 `Reroll` 与独立融合**；柱 1 锁定结论自动成为柱 2 的不可违背上位约束。当 `narrative` 位列第一支柱时，卡片必须输出**“玩家可操作、有明确代价与反馈的可交互冲突前提”**，严禁产出被动翻页纯小说大纲。

1. **1A 跨厂商并行抽卡**：从外部静态透镜池随机抽取 **4~5 个深水视角 + 1 个高反差野生突变卡**，跨厂商并行生成 5~6 张极简 `idea_card.yaml`（**≤ 220 字/张**）。
2. **1B 批量可行性 + 商业受众初筛**：判官**一次打包**审全 5~6 张卡（不展开辩论），标注核心受众、10 秒卖点钩子与可行性灯号（`GREEN / YELLOW / RED`）；**`$0` 脚本物理销毁 `RED` 卡**。
3. **1C 人类导演必选拍板（严禁全自动）**：人类从过检手牌中选 **1 张主卡**，或 **`1 主 + ≤2 副`（硬上限 3 张）**，副卡严格限定为 **`rule_mutator`（规则突变器）**或 **`flavor_plugin`（风味插件）**；不满意随时按当前支柱一键 `Reroll`。
4. **1D 两两融合兼容判官（`fusion_check.yaml`）**：单卡直通；选 ≥2 张时强制遍历全部 **`C(N,2)`** 组合（1 主 + 2 副必检全 3 对）。任一对存在核心节奏冲突、情绪气味割裂或体量乘法爆炸，即判 **`INCOMPATIBLE` 并物理硬打回 1C 重选**，绝不让 AI 硬缝缝合怪。

---

### Step 2 · 唯一双主干游戏树骨架 + 五方常驻「版本改稿收敛制」

> [!TIP]
> **为什么是「唯一一棵树 + 版本改稿制」，而不是“五人自由辩论直到词穷”？**
> 1. 游戏设计的收敛终点不是“大家吵累了停下来”，而是**每一条被提出的修改意见都必须落实为“采纳改稿 / 折中改稿 / 拍板关闭”之一，最终产出一版所有人验收无新雷的实体骨架 `v1`**；
> 2. 70%~80% 的修改单彼此并不冲突，根本不需要拉 5 个人开大会；只把真正打架的 1~3 个跨部门冲突拉进“涉事 2~3 方迷你专场”，上下文天然恒定在几百字级，永远不会爆炸！

#### 2A · 主策唯一大脑起草「唯一双主干游戏树骨架 `v0`」
主策基于 Step 1 锁定的核心概念，起草全流程唯一一棵双主干游戏树骨架：
* **`Root` 顶层锁**：商业定位 + 10 秒商店卖点 + 核心体验承诺 + **四大工种全局风格锁**（美术色板/镜头/禁区、音频编制/3 层切轨/禁区、叙事世界铁律 + 5 好 5 坏语气样句、系统 `ENT/ST/EVT` 命名与 NFR）+ **共享实体字典**（全游戏唯一主角/通用 NPC 池/通用 UI 池，子节点禁重造）；
* **`主干① SYSTEMS/SYS-*`**：跨场景核心系统目录 + 玩家完整一局主流程，且每个系统强制标明 **焦点分级 `focus_tier`**：
  * **`ANCHOR`（高光记忆位 · 全章严格 ≤2 个）**：全作最该出名场面的核心系统；
  * **`FLOW`（心流承重位 · 占 60%~70%）**：追求直觉、丝滑、低认知负担；
  * **`UTILITY`（零感基建位）**：存档/设置/基础引导，严禁巧思干扰；
* **`主干② WORLD/<大场景>/<小场景>`**：递归继承目录树（父节点承接区域公共套件/NPC 池/BGM，叶子节点只写增量 Delta），每个节点标明 `needs` 工种开关。

#### 2B · 五方常驻圆桌席位（Mandatory 必走 · 绝非“不懂再问”）

| 席位 | 身份 | 核心把关职责与发言边界 |
| :---: | :--- | :--- |
| ① | **主策（Lead）** | 统筹全盘体验承诺、批复堆 A 修改单、主持堆 B 折中、统一合稿出 `v1`。 |
| ② | **商业 / 玩家视角** | 核查目标受众清晰度、10 秒商店钩子、同类竞品差异、前 30 分钟留存与退款风险、体量与定价预期匹配。 |
| ③ | **叙事 / 文案（常驻！）** | **绝不只在剧情向游戏才出场！** 守住世界观与身份幻想、防止玩法与故事割裂。按 Step 0 推算的 **`narrative_weight_tier`** 发言：<br>• **`NARRATIVE_HEAVY`（叙事主导）**：深审核心冲突、人物弧光、伏笔回收与机制即隐喻；<br>• **`LORE_LIGHT_ATMOSPHERE`（玩法/美术主导轻叙事）**：**禁止硬塞长过场与复杂对话树**，聚焦 ① 1 句世界观包装 + 身份幻想；② 系统/道具命名不违和；③ 环境叙事、碎片文本与 5 好 5 坏语气样句。 |
| ④ | **程序（Tech）** | 核查机制实现边界可行性、状态流转死锁风险、跨系统并发耦合与非功能底线。 |
| ⑤ | **美术（Art）** | 核查全局风格统一性、视觉可读性（前景/背景/UI 对比）与中小成本资产工作量红线。 |

> **音频席位原则**：仅当本项目将 `audio`（如音游、听觉解谜）列入 `lead_pillars` 时才上主桌；其余项目音频不参与骨架层空转辩论，在 Step 3 按节点 `needs` 开关精准服务氛围感。

#### 2C ~ 2E · 四步「版本改稿收敛协议」（必然收敛 · 上下文天然不爆）

1. **第 1 步 · 四方并行独立交「结构化修改单」（`change_proposal.yaml` · 互不可见防从众）**：
   * 商业玩家、叙事文案、程序、美术独立审阅 `骨架 v0`；无真问题直接签 **`PASS`（零挑刺下限）**；
   * 只要提意见，严禁空泛吐槽，必须填齐 3 要素：**① 级别（`HARD_CONSTRAINT` 硬红线 vs `DESIGN_SUGGESTION` 体验建议）**、**② 精确节点与翻车原因**、**③ 自带可落地的替代方案（`proposed_alternative`）**。
2. **第 2 步 · `$0` 代码按节点互斥自动分拣成两堆**：
   * **堆 A：无冲突单点修改（占 ~70%~80% · 根本不开会！）**
     * 同一节点仅有一方提出修改、或各方诉求互不打架 → 直接交给主策单步批复：
       * **`HARD_CONSTRAINT`（做不了 / 体量超标 / 违背禁忌 / 严重割裂）**：主策**无权直接无视**，必须采纳写入改稿清单（若主策有不同替代方案，则升级转入堆 B 与提出方协商）；
       * **`DESIGN_SUGGESTION`（体验权衡）**：主策拥有最终拍板权，直接采纳写入改稿清单，或给出一句话理由驳回并丢入 `ideas_backlog.md`。**1 步直接关闭！**
   * **堆 B：跨部门直接打架的硬冲突（通常仅 1~3 个核心矛盾）**
     * 两方或多方对同一节点/全局约束的诉求直接互斥（如商业要求前 3 分钟高爽度钩子 ↔ 文案要求前 3 分钟压抑铺垫悬念），自动打包进堆 B。
3. **第 3 步 · 只对堆 B 开「涉事方迷你专场」，走 3 条死出口强制收敛（`conflict_resolution.yaml`）**：
   * 每个冲突单独开小房间，**只拉直接打架的 2~3 方 + 主策**，上下文**只加载该 1 个冲突与涉事树节点**（绝不混入无关部门聊天），严格走 3 条真实拍板出口：
     * **出口 ①（最优 · 折中第三方案，最多 2 轮）**：涉事方与主策共同发明一个同时满足双方底线的新改法（例：开局 60 秒手感极爽的必败梦境序章战 → 战败切入破败现实引出失忆悬念）。涉事方确认不破底线 → **立即关闭写入改稿清单**；
     * **出口 ②（谈不拢但优先级明确 · 支柱权重拍板）**：2 轮内无折中，但冲突属于“主导支柱 vs 辅助维度”且未踩死成本/技术硬红线 → **主策按 `lead_pillars` 顺序强制拍板**，记录 1 份不可变 `ADR`（附败方简短备注）后关闭；
     * **出口 ③（价值观/体量/红线硬互斥 · 人类 A/B 选择题一键定调）**：若两边支柱同级死锁，或涉及“砍体量 vs 砍品质”等无客观标准答案的老板路线选择，绝不让 AI 瞎猜和稀泥——系统将堆 B 中所有此类死结（一般最多 1~2 个）**一次性打包成带清晰代价对比的 A/B 选择题**推给人类导演，人类点选后**瞬间收敛**并写入 `ADR`！
4. **第 4 步 · 主策合稿 `骨架 v1` + 四方只验 `Diff` 回归锁死（`skeleton_diff.yaml`）**：
   * 主策根据堆 A、堆 B 全部已拍板的改稿清单，一次性重写产出 **`骨架 v1`** 与精简 **`Diff` 变更清单**（只列改动项）；
   * 四位评委**不再通读全文，只读 `Diff`**，回答一个确定性是非题：*“你提的硬红线修好了吗？主策改稿有没有顺手把你这边弄炸？”*
   * 全员 `OK` → **骨架正式冻结为 `frozen_game_tree_skeleton.yaml`！** 若某处改动意外引发新连锁副作用，仅针对该 1 个新冲突补跑 1 次第 3 步（**硬上限最多修订至 `v2` 强制终结**，严禁无限返工）。

#### Anti-Boundary-Crossing Schemas（Step 2 版本改稿收敛）

**1. `change_proposal.yaml`（评委提交的结构化修改单）**

```yaml
schema_version: "change_proposal/v2"
skeleton_version: "v0"
reviewer_role: "commercial_player"        # commercial_player | narrative | tech | art
verdict: "PROPOSE_CHANGES"                # PASS | PROPOSE_CHANGES
proposals:
  - proposal_id: "CP-COM-01"
    severity: "HARD_CONSTRAINT"           # HARD_CONSTRAINT(主策无权无视) | DESIGN_SUGGESTION(主策可采纳或驳回)
    target_tree_path: "WORLD/Act0_Intro"
    failure_reason: "前 5 分钟纯步行对话无核心交互钩子，Steam 试玩前 10 分钟流失与退款风险极高。"
    proposed_alternative: "在开场第 1 分钟插入一次 60 秒微缩版核心抉择/呈词教学局，立住核心玩法体感。"
```

**2. `conflict_resolution.yaml`（堆 B 迷你专场收敛记录）**

```yaml
schema_version: "conflict_resolution/v2"
conflict_id: "CONF-01"
target_tree_path: "WORLD/Act0_Intro"
involved_roles: ["lead_designer", "commercial_player", "narrative"]
competing_proposals: ["CP-COM-01", "CP-NAR-02"]
exit_type: "COMPROMISE_THIRD_WAY"         # COMPROMISE_THIRD_WAY | PILLAR_WEIGHT_RULING | HUMAN_AB_CHOICE
rounds_used: 1                            # 出口①硬上限: 2
final_decision: "开局直接切入 60 秒「渡口误饮前的真假证词试探」快节奏微局，既有即时交互爽点，又自然埋下身份暴露悬念。"
all_parties_bottom_line_safe: true
adr_ref: null                             # 出口②/③必须落盘不可变 ADR-xxx.yaml
```

---

### Step 3 · 沿同一棵双主干树单遍填充（节点强解耦上下文）

**核心原则**：直接沿 Step 2 冻结的 `frozen_game_tree_skeleton.yaml` 下钻填肉，**绝不走第二遍**！每个树节点打开**独立一次性私有上下文**，只加载 `Root 全局锁 + 父节点摘要 + 本节点骨架`，填完立刻销毁，彻底隔绝跨节点污染与上下文爆炸；**严禁硬编码总字数**，篇幅随游玩时长与系统个数自然伸缩。

```text
frozen_game_tree_skeleton.yaml（唯一一棵树 · 全树只读 Root 锁）
├── 主干 ①：SYSTEMS/SYS-*（3A 先行填充 · 系统牵头 · 1 遍同时出玩法细则 + 四工种需求条目）
│    ├── SYS-01..SYS-N（ANCHOR ≤2 开轻量微讨论打磨亮点；FLOW/UTILITY 快通道直写够用即止）
│    └── 主干①收口：锁定权威 ST_* / EVT_* 字典 + 产出《系统交互优先级矩阵》封死并发接缝
└── 主干 ②：WORLD/<大场景>/<小场景>（3B 再填 · 内容支柱叙事/美术牵头 · 叶子可并行）
     ├── 大场景父节点（定义区域公共素材包 / 区域 NPC 池 / 区域主 BGM）
     └── 小场景叶子节点（继承父级只写 Delta + 系统挂精确 ST_*/EVT_* + 按 needs 唤醒音频等工种）
```

1. **3A 先填主干① `SYSTEMS/SYS-*`（系统牵头）**：
   * 每个系统节点一次性填齐核心规则 5 槽位（`entry_trigger / core_rules / win_exit / fail_exit / acceptance_oracle`）+ `experience_intent` + 对应的四工种纯需求项（不再两阶段重复写作）；
   * `ANCHOR` 高光系统允许拉涉事工种做 1 轮轻量微打磨（在零新增系统、零膨胀的前提下挖出记忆点）；`FLOW / UTILITY` 直接走快通道写清即止；
   * 主干①末尾权威锁定全游戏 `ST_* / EVT_*` 字典，并统一产出 **`system_interaction_matrix`** 仲裁跨系统同帧/并发冲突。
2. **3B 再填主干② `WORLD/<大场景>/<小场景>`（内容支柱牵头 · 叶子并行）**：
   * 由内容主导支柱（**叙事或美术**）牵头写场景体验与节奏，不再由系统硬领跑场景；系统负责挂载主干①已锁定的精确 `ST_* / EVT_*` 触发钩子；
   * 严格按节点 `needs` 开关唤醒工种（**音频在此精准按需切入服务氛围感**）；未勾选工种直接跳过 `$0` 并在归并时显式生成 `explicit_na_refs`；
   * 四工种同步各输出 ≤150 字大白话 **`understanding_echo`**（*“我理解这游戏实际玩起来的氛围感受是什么，以及我绝不会把它做成哪 2 种样子”*），防止四张表各自跑偏。
3. **3C `$0` Python `Tree Reduce`（DFS 确定性归并）**：
   * 深度优先遍历整棵已填好的树，自动将 `Root` 四锁装配为四张纯需求表上栏 `global_constraints`，将全部节点增量（自动附带 `tree_path` 血缘路径）归并进下栏 `stage_deliverables`，同时生成草稿态 `MASTER_GDD.md` 与 `gdd_index.yaml`。

---

### Step 4 · 写后硬规则审计与体验体检（先自由创作、写后再查）

> 策划案确有必须回答的硬规则底线，但应作为**写后审计检查门**执行，绝不在写前预注入考纲把创作变成僵硬填空题。

#### 4A · 策划案硬规则 `$0` 机械检查（零放水）
1. **5 槽位完备性**：每个系统必须完整回答 `entry_trigger / core_rules / win_exit / fail_exit / acceptance_oracle`；
2. **零占位词扫描**：物理拦截 `TBD / TODO / 待定 / 同上 / 略`；
3. **零遗漏双向覆盖**：每条需求必须命中有效 `linked_gdd_ref`（禁偷加新玩法），且四表各自满足 `covered_gdd_ids ∪ explicit_na_ids == ALL_GDD_MODULE_IDS`（消灭静默漏项）；
4. **纯 What 防线**：`system_requirements.yaml` 过实现词黑名单（严禁 `Godot / Unity / Unreal / GDScript / C# / MonoBehaviour / CharacterBody2D / SceneTree / .gd / .cs / Prefab / ShaderGraph` 等任何 How 细节）；
5. **跨表闭合与共享实体防重造**：四表 `ST_* / EVT_*` 集合精确闭合（零悬空引用、零死事件），且禁止子节点重造 `Root` 共享实体。

#### 4B · 轻量体验心流、焦点平衡与语义保真审计（异构单轮 · 零挑刺下限）
1. **首 5 分钟学习负荷 + 紧松张弛心流曲线**：前 5 分钟抛给玩家的核心新概念 ≤ 3 个，高压博弈后必须有低认知负担消化段；
2. **焦点分级双向防线**：对 `ANCHOR` 位查 **`FLAT_DESIGN`**（防白开水教科书写法，在零涨体量下逼出微精彩）；对 `FLOW / UTILITY` 位查 **`OVER_DESIGNED`**（防瞎抖机灵毁心流）；
3. **语义保真与反割裂校验**：将 4 表 `understanding_echo` 与 `MASTER_GDD` 体验意图并排比对，核查叙事/世界观与玩法、美术在落盘需求中是否一致，并对照外部 `Canon Registry` 防吃书；
4. **`GOLDEN_SPARK` 物理旁路**：审计或填肉过程中冒出的**超体量惊艳好点子**，严禁回灌逼正文膨胀，物理旁路置顶写入 `memory/ideas_backlog.md`（标明体量代价）留待人类终审决定。

> **定向补丁闭环**：仅当 4A 或 4B 发现**真实缺失或客观冲突**时，精准回跳 Step 3 对**涉事单个树节点**打补丁并重跑 `Tree Reduce`，**绝不整篇推倒重写**！

---

### Step 5 · 人类导演终审交付 & 外部记忆写回

1. **5A 人类导演终审首屏**：一屏集中呈现 ① 商业定位、世界观钩子与核心体验承诺；② 四工种 3 句 `understanding_echo` 同屏对照；③ 本轮关键跨部门权衡与 `ADR` 裁决摘要；④ 置顶 `GOLDEN_SPARK` 彩蛋是否破格纳入。支持指定任意 `tree_path` 节点定向微调。
2. **5B 冻结签发 `Handoff Bundle` → Layer 2 编排层**：导演签字后，代码原子生成带 `canonical_sha256` 与逐文件哈希的固定交接包（字段契约详见 [layer1_to_orchestrator_contract.md](layer1_to_orchestrator_contract.md)，**100% 向后兼容**）。
3. **5C 外部长期记忆写回**：自动增量写入 `canon_registry.yaml`，归档本轮所有不可变 `ADR`，沉淀验证有效的新通用词卡，供后续章节或跨项目复用。

---

## 五、协议级硬禁令清单（Hard Prohibitions）

1. **严禁无休止自由群聊与“吵累了停表”**：所有骨架评审必须走结构化修改单 + `$0` 冲突分拣 + 3 条死出口 + `Diff` 验收；禁止把无关部门拉进大锅炖群聊。
2. **严禁主策无视 `HARD_CONSTRAINT` 硬红线，也严禁非阻塞灵感回灌正文**：硬红线必须改稿或进堆 B 解决；被驳回的 `DESIGN_SUGGESTION` 与超体量 `GOLDEN_SPARK` 物理剥离进 `ideas_backlog.md`。
3. **严禁写前预注入死考纲或标杆样板**：保持创作锋芒与多样性，必答规则统一放到 Step 4 写后硬规则审计执行。
4. **严禁双主干树走两遍或硬编码 GDD 字数**：全流程只有一棵唯一双主干树，篇幅随流程与系统个数自然伸缩。
5. **严禁全自动盲选创意牌或强缝不兼容卡牌**：Step 1C 必由人类挑牌；Step 1D 任一对 `INCOMPATIBLE` 物理硬打回。
6. **严禁轻叙事游戏被文案硬塞长剧情包袱**：叙事常驻但严格受 `narrative_weight_tier` 约束，玩法主导项目严禁硬加长过场与对话树。
7. **严禁复活“圣经”长文或在需求表中夹带任何 How 实现细节**：`system_requirements.yaml` 必须 100% 通过实现词黑名单扫描。

---

## 六、长期大项目增量演进重入机制（Delta RFC）

当项目进入长周期多章节研发，或下游编排器在**试玩反馈、视觉首帧验收、范围裁剪**中需要修改需求时，讨论层通过 **Delta RFC 模式** 轻量重入，绝不推翻既有资产重来：

1. **输入触发**：接收下游提交的 `change_request.yaml`（标明 `base_spec_version`、受影响节点/需求 ID 与变更诉求），同时挂载外部记忆层（`canon_registry.yaml`、历史 `ADR` 与当前冻结交接包）；
2. **按变更级别自动路由**：
   * **Tier A · 局部口径 / 验收 / 数值补清**：直接跳过 Step 0~2，定位到对应树节点在 Step 3 局部修订 → 重跑 `$0 Tree Reduce` 与 Step 4 写后硬规则审计；
   * **Tier B · 新章节内容扩充 / 局部机制微调**：走轻量 Step 0（核对既有边界与 `Canon`）→ Step 1 针对新章节抽卡融合 → Step 2/3 仅向原树增量挂载新子树节点（不动既有 `Root` 全局锁）；
   * **Tier C · 顶层玩法 / 核心支柱变更**：全链路重跑 Step 0~5，强制核查与历史 `ADR` 的冲突并追加新 `ADR` 声明废止旧决议；
3. **确定性升版交付**：签发新版本号交接包（如 `v1.0.0 → v1.1.0`，携带 `parent_version`）并自动生成 **`diff_summary.yaml`**（精确列出 `added_ids / modified_ids / deprecated_ids / unchanged_ids`），让第二层编排器直接执行 DAG 增量标脏重排，100% 保留未受影响的已完成下游任务。

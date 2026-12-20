# 第一层：讨论层（Deliberation Plane）工程设计规范（v2.1）

> [!IMPORTANT]
> 本规范为 **2D / 轻 2.5D 风格化游戏多 Agent 工作流（v5.0 重构版）** 中 **第一层（讨论层）** 的 **v2.1 单树 + 版本改稿收敛完善版** 工程规约。在 v2.0 单树与版本改稿框架基础上，本版补齐了 6 项工程闭环优化（同时对第二层编排器交接契约保持 **100% 向后兼容**）：
> 1. **纯角度自由发散 + 玩法骨架绑定（Step 1）**：发散与算账物理分离——1A 只喂单纯的**切入角度（Angle）**，不塞机制模板、不提前算成本防锁死脑洞；卡片只卡 **「具体动作 / 博弈代价 / 反差钩子」三句玩法骨架**（逼创意落到能玩的动作而非散文），超体量与伪玩法统一留给 1B 判官集中过滤（`YELLOW` 附缩水可行改法），同时支持 `refine` 快通道、柱 2 回溯柱 1 与融合 `ADAPTABLE` 中间态；
> 2. **防锚定与真语义分拣（Step 2）**：主策起草 `v0` 前由第一主导支柱先发 3~5 句定调备忘；冲突分拣升级为 **「`$0` 路径血缘初聚 + 轻量语义冲突归类 + 主策主动升级权」**；`v2` 仍有硬红线时强制升级人类拍板，改 `Root` 自动附带受影响子节点影响面；
> 3. **骨架即锁映射与符号签名（Step 2 → Step 3）**：在冻结骨架中提前定死 `tree_path ↔ GDD-Mxx` 映射、`ST_*/EVT_*/IN_*` 符号签名表与 `onboarding_phase` 时间轴，确保 Step 3A 系统节点真并行零命名漂移；
> 4. **场景两拍接力与全局复述归位（Step 3）**：明确 3A（通用系统表现）与 3B（场景绑定内容）产出分工；3B 场景实行 **“牵头方先写 5 行情绪节拍 → 其余工种并行填肉”**（零开会、防割裂）；`understanding_echo` 挪至 3C 归并整张表之后统一生成；
> 5. **写后审计熔断与第一层树快照持久化（Step 4 / Delta RFC）**：Step 4 补丁设 2 轮熔断上限与签名联动检查；明确第一层内部持久化目录 `.deliberation/<project_id>/<spec_version>/` 保留树源码快照，Delta RFC 升版由 `$0` 脚本确定性算出 `diff_summary.yaml`；
> 6. **与第二层编排器现网代码无缝对齐**：写死 `canonical_sha256` 规则，ADR/参考图纳入 `manifest.files`，补齐可选 `size_hint` 及向后兼容的 `[IN_*]` / `[AC]` 机读前缀约定。
>
> 若你是第二层（编排器）开发者，请直接对接冻结接口文档：**[第一层 → 编排器固定输出契约（layer1_to_orchestrator_contract.md）](layer1_to_orchestrator_contract.md)**。

---

## 一、定位、边界与八条工程铁律

| 维度 | 工程铁律 |
| :--- | :--- |
| **作品体量与定位** | 面向**中小成本、风格化、高广度**的 2D / 轻 2.5D 游戏；明确拒绝写实 2A/3A 重 3D 管线，不预设底层引擎，不写死单一游戏品类。 |
| **职责纯度（只管 What，不教 How）** | 讨论层只产出**「需要什么（纯业务/内容需求与客观验收标准）」**与**「可行性确认」**；**严禁编写任何引擎绑定、类名、节点树、脚本路径或代码实现教程**。 |
| **彻底取消“圣经”概念** | 全量收口为 **1 份《核心总策划案》 + 4 张工种纯需求表（叙事/美术/音频/程序系统）**；每张纯需求表严格分为 **上栏 `global_constraints`（全局长期不变约束）+ 下栏 `stage_deliverables`（本阶段交付清单与验收标准）**。 |
| **唯一大脑 + 唯一双主干树** | 主策（Lead Designer）始终统筹全盘体验与合稿拍板（起稿前吸收第一支柱 3~5 句定调备忘防盲区），绝不按分支轮换不同 Owner 导致拼装割裂；整棵双主干游戏树从骨架到填肉只走一遍，并在第一层内部持久化树源码快照以支撑增量演进。 |
| **五方常驻圆桌 + 版本改稿收敛** | 主策、商业/玩家视角、**叙事/文案（常驻，按浓度档位限幅）**、程序、美术五方在骨架阶段必走评审；用**「修改单分级 → 路径初聚 + 轻量语义冲突分拣 → 局部解题/拍板 → `v1 Diff` 验收（`v2` 仍踩红线交人类裁决）」**替代无休止群聊辩论。 |
| **人类审美与路线主权** | Step 1 抽卡必由人类导演亲自挑牌（禁全自动盲选）；Step 2 遇价值观/体量硬互斥时一次性打包带代价的 **A/B 选择题**由人类一键定调；Step 5 人类导演终审签字冻结。 |
| **先自由创作、写后硬规则审计** | 绝不在写前预注入十几条死考纲或标杆样板束缚创意；写完后统一过 `$0` 机械硬规则与体验/保真体检，仅对真缺口单节点打补丁。 |
| **热插拔底座 + 厂商无关外部记忆** | 所有角色通过统一 `RuntimeAdapter` 热插拔 **Direct API** 或 **原厂原生 Agent CLI**；外部长期记忆（静态词卡库、`Canon Registry`、不可变 `ADR`、既有纯需求表）全为纯文本结构化文件，跨阶段/跨节点上下文即用即毁。 |

---

## 二、完整六步执行流程图（Step 0 ~ Step 5）

![第一层讨论层单树与版本改稿收敛架构图（v2.0 基线，最新 v2.1 完整流程见下方 Mermaid）](assets/deliberation_layer_flowchart.png)

<details>
<summary>展开可复制的 v2.1 扁平 Mermaid 源码（无嵌套子图，兼容全版本解析器）</summary>

```mermaid
flowchart TD
    UserIn["用户输入：5行极简定界表单 OR 原始灵感 / Delta RFC"]
    ExtMem["外部长期记忆与内部树快照：纯角度词卡库 · Canon Registry · 历史 ADR · .deliberation 树快照"]

    S0["Step 0 轻量定界入口：5行表单 $0 直通 OR 1次轻量解析(source_quote) + 选 diverge/refine 模式 + 极轻硬伤拦截"]
    S1Draw["Step 1A 按 lead_pillars 顺序逐柱抽卡（1A纯角度自由发散不限脑洞 · 卡「动作/代价/反差钩子」玩法三句 / refine: 1原意+2换角度对照）"]
    S1Screen["Step 1B 批量可行性+去伪玩法+商业受众初筛（$0销毁RED卡 · YELLOW附1句缩水可行改法）"]
    S1Pick["Step 1C 人类导演必选拍板（1主 或 1主+≤2副，支持本柱 Reroll 或解锁柱1回溯）"]
    S1Fuse["Step 1D 两两融合兼容判官（遍历 C(N,2)：COMPATIBLE / ADAPTABLE附约束确认 / INCOMPATIBLE硬打回）"]

    S2Brief["Step 2A-0 第一主导支柱 3~5 句开局定调备忘（防主策锚定偏差）"]
    S2Draft["Step 2A 主策唯一大脑起草唯一双主干树骨架 v0（Root四锁 + GDD映射 + ST/EVT/IN符号签名 + onboarding_phase）"]
    S2Review["Step 2B-2C 五方常驻圆桌盲审 v0 + 路径血缘$0初聚 + 1次轻量语义冲突归类"]
    S2PileA["Step 2D-A 堆A 无冲突单点修改：不开会！主策单步批复关闭（硬红线不可无视，可主动升级进堆B）"]
    S2PileB["Step 2D-B 堆B 跨部门硬冲突(1~3个)：涉事2~3方+主策迷你专场（折中方案 / 支柱权重拍板 / 人类A-B选择题）"]
    S2Diff["Step 2E 主策合稿骨架 v1 + Diff（改Root附受影响子节点摘要）→ 四方只验 Diff（最多至 v2，仍踩红线转人类拍板）"]

    S3Sys["Step 3A 沿同一棵树先填主干① SYSTEMS/*（符号已锁定可真并行 · 仅出规则与跨场景通用表现 + system_interaction_matrix）"]
    S3World["Step 3B 再填主干② WORLD/*（两拍接力不开会：牵头方先写5行情绪节拍 → 其余唤醒工种并行填场景绑定需求 + size_hint）"]
    S3Copy["Step 3B+ 文案填充（玩法/美术/音频定稿后：叙事文案主笔统一产出角色名册、每场景短对白/旁白简报/界面提示文案，并入现有叙事需求表格式）"]
    S3Reduce["Step 3C $0 Python Tree Reduce（DFS 确定性归并草稿包：MASTER_GDD + gdd_index + 4张纯需求表）"]
    S3Echo["Step 3D 四工种整表反向复述（读各自归并后完整需求表，各出≤150字 understanding_echo）"]

    S4Audit["Step 4 写后硬规则审计与体验体检（$0 5槽位/零TBD/双向N-A/零How/首5分钟≤3概念/ID闭合 + 轻量体验/抽象层/回述/Canon体检，补丁≤2轮熔断）"]
    S5Review["Step 5A 人类导演终审首屏（卖点体验 + 4表 understanding_echo 对照 + ADR摘要 + 置顶 GOLDEN_SPARK）"]
    S5Freeze["Step 5B 冻结 Handoff Bundle 交付 Layer 2（含 ADR/参考图哈希与对齐规范 canonical_sha256）"]
    S5Mem["Step 5C 持久化 .deliberation 树源码快照 + 回写外部长期记忆（Canon / ADR / 复用词卡）"]

    UserIn --> S0
    ExtMem -.->|按需只读 Canon / 词卡 / 树快照| S0
    S0 --> S1Draw
    S1Draw --> S1Screen
    S1Screen --> S1Pick
    S1Pick -.->|本柱 Reroll 或解锁柱1回溯| S1Draw
    S1Pick --> S1Fuse
    S1Fuse -.->|INCOMPATIBLE 硬拒重选| S1Pick
    S1Fuse -.->|锁定柱1结论 抽柱2卡片| S1Draw
    S1Fuse --> S2Brief

    S2Brief --> S2Draft
    S2Draft --> S2Review
    S2Review --> S2PileA
    S2Review --> S2PileB
    S2PileA -.->|主策主动升级| S2PileB
    S2PileA --> S2Diff
    S2PileB --> S2Diff
    S2Diff -->|骨架+映射+符号表冻结| S3Sys

    S3Sys -->|系统交互矩阵收口| S3World
    S3World --> S3Copy
    S3Copy --> S3Reduce
    S3Reduce --> S3Echo
    S3Echo --> S4Audit
    S4Audit -.->|仅真缺口单节点定向补丁(≤2轮)| S3Sys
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
| Step 1A | **`Card Generators`（跨厂商抽卡池）** | 5~6 并发（`refine` 模式 3 并发） | 只注入单纯的**切入角度**词卡（不塞机制模板、不做成本自检，彻底松绑脑洞），跨厂商并行产出带 **「具体动作 / 博弈代价 / 反差钩子」** 三句玩法骨架的极简 `idea_card.yaml`。 |
| Step 1B / 1D | **`Feasibility & Fusion Judge`（可行性与融合判官）** | 1（按步隔离） | Step 1B 集中算账：筛查超体量、剔除“点下一步”伪玩法、标商业受众，对 `YELLOW` 卡附 1 句缩水可行改法；Step 1D 逐对检验 `C(N,2)` 融合兼容性（输出 `COMPATIBLE / ADAPTABLE / INCOMPATIBLE` 三态）。 |
| Step 2（常驻圆桌） | **四位常驻评审席位**：① 商业/玩家视角、② **叙事/文案（常驻！）**、③ 程序（Tech）、④ 美术（Art） | 4 并行（第一支柱开局定调 / 盲评 `v0` / 局部进堆 B / 仅验 `Diff`） | 第一主导支柱在 2A 前提交 3~5 句开局定调备忘防锚定；四方围绕实体骨架提交带等级与替代方案的修改单；仅在涉事冲突时进入堆 B 迷你专场；终检只验 `v1 Diff`（附 `Root` 变更影响面）。*(音频仅在音游/听觉核心支柱上主桌，其余留到 Step 3 按 `needs` 服务氛围。)* |
| Step 2C（冲突分拣） | **`Conflict Triage`（`$0` 路径初聚 + 轻量语义归类）** | 本地脚本 + 1 次轻量调用 | 先由 `$0` 代码按 `target_tree_paths[]` 与父子血缘聚合显性碰撞，再做 1 次低成本语义归类（仅读修改单摘要）捕获跨节点隐性互斥，精准分拣堆 A / 堆 B。 |
| Step 3（单遍填肉） | **四工种纯需求专家**（系统 / 叙事 / 美术 / 音频）+ Step 3B+ **文案主笔**（叙事文案） | 按树节点按需并行（一次性私有上下文）；3B+ 单笔通读全案 | 沿同一棵冻结骨架树单遍填肉：3A 系统牵头仅写规则与跨场景通用表现；3B 场景实行 **“牵头方先写 5 行情绪节拍 → 其余被唤醒工种并行填场景绑定需求”**；**3B+ 在玩法/美术/音频定稿后由文案主笔统一产出角色名册与全部场景的短对白、旁白/简报、界面提示文案（即使 `needs.narrative=false` 或 `LORE_LIGHT` 也必须产出，不写长对话树），按现有 narrative 需求表格式并入**；3C 归并后由四工种基于各自整张表独立产出 3 句 `understanding_echo`。 |
| Step 4（写后审计） | **`Experience & Fidelity Auditor`（轻量体验与保真审计）** | 1（异构独立会话） | 写后单轮体检：紧松心流曲线、`ANCHOR/FLOW` 焦点平衡、纯 What 抽象层核查（防代码架构渗透）、四表整表 `understanding_echo` 语义对齐、叙事玩法防割裂与 `Canon` 防吃书（零挑刺下限；自动补丁最多 2 轮熔断）。 |
| Step 0 / 1 / 2 / 3 / 4 / 5 | **`Deterministic Guards`（`$0` 确定性脚本）** | 本地代码执行 | 5 行表单直通、物理销毁 `RED` 卡、路径血缘初聚、`Root` Diff 影响面提取、DFS `Tree Reduce`、5 槽位/零 `TBD`/首 5 分钟概念计数/双向 N/A/零 How/ID 闭合机械检查、规范化 `canonical_sha256` 签名、`diff_summary.yaml` 自动生成。 |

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

  conflict_triage:                      # Step 2C 轻量语义冲突归类（仅读修改单摘要，成本极低）
    adapter: api
    model: "fast-reasoning"
    context_policy: fresh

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
   * 用户直接填写 5 项：① 种子设想；② `Negative` 排雷禁忌；③ 中小风格化体量 `scope_tier`（`micro_2d | indie_stylized_2d | indie_light_25d`）；④ 主导支柱序 `lead_pillars`（1~2 个，**顺序即权重**）；⑤ 可选参数：发散模式 `ideation_mode`（`diverge` 默认发散抽卡 | `refine` 灵感已成熟走轻量精炼对照）与参考/既有项目 ID。
   * 代码直接生成 `step0_boundary.yaml`，并按 `lead_pillars` 自动推算补集 `derived_pillars` 与 **`narrative_weight_tier`**（`narrative` 在 `lead_pillars` 中 → `NARRATIVE_HEAVY`；不在其中 → `LORE_LIGHT_ATMOSPHERE`）。
2. **路径 B（粘贴自然语言长段灵感 → 1 次轻量解析）**：
   * 仅调用 1 次轻量提取生成 `step0_boundary.yaml`（`additionalProperties: false`，≤ 400 字）；每条 `explicit_anchors` 强制携带 `source_quote`（原文逐字子串校验），彻底禁止 AI 脑补未说出口的玩法；未定维度显式列入 `open_slots_for_step1`（若核心玩法/世界观/风格均已高度明确，自动推荐 `ideation_mode: refine`）。
3. **极轻硬伤拦截**：仅拦两件事——① 用户输入自身明显自相矛盾；② 明显突破中小体量（要求写实 3A 重 3D 开放大世界）。无硬伤静默放行，不没事找事。

---

### Step 1 · 纯角度自由抽卡、玩法骨架绑定与硬融合

**定位**：全层创意发散与筛选引擎。按 `lead_pillars` 顺序（1~2 柱）**逐柱独立执行抽卡、独立 `Reroll` 与独立融合**；柱 1 锁定结论自动成为柱 2 的不可违背上位约束。

> [!TIP]
> **怎么做到「既不限制脑洞发散，又保证一定落到好玩的玩法上」？**
> 核心就两条：**① 发散与算账物理分离**——1A 只喂单纯的**切入角度**（如反客为主、信息差、时间倒逼、代价反转、微观切大事件），绝不塞现成机制模板、绝不让生成模型边想脑洞边算成本；同一角度撞不同用户的题材素材，自然会生出千变万化的脑洞。**② 卡玩法形态，不卡脑洞方向**——不限制想什么，只要求每张卡用 3 句大白话交出玩法骨架（干嘛 / 纠结啥 / 反差在哪），写不出动作和代价的空洞设定天然交不了卷；算账与踢伪玩法全交给 1B，好不好玩交给 1C 人类对比拍板。

1. **1A 跨厂商并行抽卡（只喂纯角度 · 彻底松绑发散）**：
   * **`diverge` 模式（默认）**：从纯角度词卡库抽取 **4~5 个不同切入角度 + 1 个高反差野生角度**，跨厂商并行生成 5~6 张极简 `idea_card.yaml`（**≤ 220 字/张**）；
   * **`refine` 模式（灵感已高度成型快通道）**：仅生成 **1 张原意精炼卡 + 2 张“仅微调切入角度”的对照卡**，帮人类快速比对张力；
   * **卡片形态硬约定（不限内容，只卡玩法骨架）**：每张卡不写散文式剧情梗概，必须填齐 3 句大白话——① **`core_verb`（玩家手头在干嘛）**：具体可操作的交互动作；② **`tension_tradeoff`（最爽或最纠结的那一下）**：博弈张力、贪心代价与翻车风险；③ **`angle_hook`（这个角度带来的反差钩子）**：与常规套路相比新鲜/好玩在哪。
2. **1B 批量可行性 + 去伪玩法 + 商业受众初筛（集中算账）**：
   * 判官**一次打包**审全组手牌（不展开辩论），集中做两刀过滤：① 拦下明显超出当前 `scope_tier` 实际可做能力的超体量卡；② 踢掉表面写玩法实则只是“点下一步/播片”的**伪玩法卡**；
   * 标注核心受众、10 秒卖点钩子与可行性灯号（`GREEN / YELLOW / RED`）：**`$0` 脚本物理销毁 `RED` 卡**；对好玩但略超体量的牌标 **`YELLOW` 并附 1 句缩水可行改法**，保住好脑洞不误杀。
3. **1C 人类导演必选拍板（对比挑出“真有意思”，严禁全自动）**：人类从不同角度撞出的过检手牌中选 **1 张主卡**，或 **`1 主 + ≤2 副`（硬上限 3 张）**，副卡严格限定为 **`rule_mutator`（规则突变器）**或 **`flavor_plugin`（风味插件）**；不满意随时按当前支柱一键 `Reroll`。**多支柱回溯阀**：若在柱 2 反复抽卡仍难以与柱 1 配出合理方案，允许人类显式触发 **`UNLOCK_PILLAR_1`** 解锁并回退重选柱 1，避免串联死锁。
4. **1D 两两融合兼容判官（`fusion_check.yaml`）**：单卡直通；选 ≥2 张时强制遍历全部 **`C(N,2)`** 组合（1 主 + 2 副必检全 3 对），每对输出三态判词：
   * **`COMPATIBLE`**：直接通过；
   * **`ADAPTABLE`**：存在轻微摩擦但可调和——判官附 **1 句明确融合边界条件**，由人类一键确认后写入上位约束即放行，减少无方向盲目重抽；
   * **`INCOMPATIBLE`**：存在核心节奏冲突、情绪气味割裂或体量乘法爆炸——**物理硬打回 1C 重选**，绝不让 AI 硬缝缝合怪。

---

### Step 2 · 唯一双主干游戏树骨架 + 五方常驻「版本改稿收敛制」

> [!TIP]
> **为什么是「唯一一棵树 + 版本改稿制」，而不是“五人自由辩论直到词穷”？**
> 1. 游戏设计的收敛终点不是“大家吵累了停下来”，而是**每一条被提出的修改意见都必须落实为“采纳改稿 / 折中改稿 / 拍板关闭”之一，最终产出一版所有人验收无新雷的实体骨架 `v1`**；
> 2. 70%~80% 的修改单彼此并不冲突，根本不需要拉 5 个人开大会；只把真正打架的 1~3 个跨部门冲突拉进“涉事 2~3 方迷你专场”，上下文天然恒定在几百字级，永远不会爆炸！

#### 2A · 第一支柱开局定调 + 主策唯一大脑起草「唯一双主干游戏树骨架 `v0`」
* **2A-0 · 第一主导支柱开局定调备忘（防锚定偏差）**：当 `lead_pillars[0]` 非纯 `gameplay`（例如为 `narrative` 或 `art`）时，在主策起稿 `v0` **之前**，先由对应主导工种输出 **3~5 句极简定调备忘（`pillar_brief`）**，明确不可牺牲的核心视觉/情绪抓手与体验禁区，防止主策单人起草时无意识写成“纯系统模板”带偏全局。
* **2A · 主策起草唯一双主干树骨架 `v0`**：基于 Step 1 锁定概念与 `pillar_brief`，起草全流程唯一一棵树，并在骨架层**一次性锁死与下游契约对齐的三项结构锚点**：
  * **`Root` 顶层锁**：商业定位 + 10 秒商店卖点 + 核心体验承诺 + **四大工种全局风格锁**（美术色板/镜头/禁区、音频编制/3 层切轨/禁区、叙事世界铁律 + 5 好 5 坏语气样句、系统 `ENT/ST/EVT/IN` 命名与 NFR）+ **共享实体字典**（全游戏唯一主角/通用 NPC 池/通用 UI 池，子节点禁重造）；
  * **`主干① SYSTEMS/SYS-*`**：跨场景核心系统目录 + 玩家完整一局主流程，且每个系统强制标明三项字段：
    * **`gdd_id` 确定性映射**：每个核心系统 `SYS-xxx` 1:1 映射一个 `GDD-Mxx`（纯跨系统场景包可按需设 `GDD-Wxx`），彻底打通树节点与第二层编排器建图锚点；
    * **焦点分级 `focus_tier`**：**`ANCHOR`（高光记忆位 · 全章严格 ≤2 个）** / **`FLOW`（心流承重位 · 占 60%~70%）** / **`UTILITY`（零感基建位）**；
    * **解锁时间轴 `onboarding_phase`**：`first_5min | early | mid | climax`（支撑 Step 4A 机械统计首 5 分钟学习负荷）；
  * **全局符号签名草案（`symbol_registry`）**：在骨架中预先声明全游戏核心 `ST_*`（值域/Owner）、`EVT_*`（Owner）与 `IN_*`（动作 ID/Owner）**仅限符号签名、不写详细规则**，消除 Step 3A 多系统并行填肉时的跨系统命名漂移；
  * **`主干② WORLD/<大场景>/<小场景>`**：递归继承目录树（父节点承接区域公共套件/NPC 池/BGM，叶子节点只写增量 Delta），每个叶子强制标明 `needs` 工种开关、`linked_gdd_refs[]`（精确归属的 `GDD-Mxx`）与 `onboarding_phase`。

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
   * 只要提意见，严禁空泛吐槽，必须填齐 3 要素：**① 级别（`HARD_CONSTRAINT` 硬红线 vs `DESIGN_SUGGESTION` 体验建议）**、**② 精确影响路径数组 `target_tree_paths[]` 与翻车原因**、**③ 自带可落地的替代方案（`proposed_alternative`）**。
2. **第 2 步 · 两级冲突分拣（`$0` 路径血缘初聚 + 1 次轻量语义冲突归类）**：
   * 先由 `$0` 代码按 `target_tree_paths[]`、父子血缘与 `Root` 全局域做显性碰撞聚合，再执行 **1 次极低成本语义冲突归类**（仅输入全部修改单摘要，不含大文档），精准捕获“修改路径不同但体验/资源逻辑互相打架”的跨节点冲突，切分为两堆：
   * **堆 A：无冲突单点修改（占 ~70%~80% · 根本不开会！）**
     * 仅有一方提出、或语义互补互不打架 → 直接交给主策单步批复：
       * **`HARD_CONSTRAINT`（做不了 / 体量超标 / 违背禁忌 / 严重割裂）**：主策**无权直接无视**，必须采纳写入改稿清单（若主策有不同替代方案，则主动触发 **`ESCALATE_TO_PILE_B`** 转入堆 B 与提出方协商）；
       * **`DESIGN_SUGGESTION`（体验权衡）**：主策拥有最终拍板权，直接采纳写入改稿清单，或给出一句话理由驳回并丢入 `ideas_backlog.md`；若主策肉眼发现跨节点隐性冲突，同样可主动 **`ESCALATE_TO_PILE_B`**。**绝大多数 1 步直接关闭！**
   * **堆 B：跨部门直接打架的硬冲突（通常仅 1~3 个核心矛盾）**
     * 同节点或跨节点诉求直接互斥（如商业要求前 3 分钟高爽度钩子 ↔ 文案要求前 3 分钟压抑铺垫悬念），自动打包进堆 B。
3. **第 3 步 · 只对堆 B 开「涉事方迷你专场」，走 3 条死出口强制收敛（`conflict_resolution.yaml`）**：
   * 每个冲突单独开小房间，**只拉直接打架的 2~3 方 + 主策**，上下文**只加载该 1 个冲突与涉事树节点**（绝不混入无关部门聊天），严格走 3 条真实拍板出口：
     * **出口 ①（最优 · 折中第三方案，最多 2 轮）**：涉事方与主策共同发明一个同时满足双方底线的新改法（例：开局 60 秒手感极爽的必败梦境序章战 → 战败切入破败现实引出失忆悬念）。涉事方确认不破底线 → **立即关闭写入改稿清单**；
     * **出口 ②（谈不拢但优先级明确 · 支柱权重拍板）**：2 轮内无折中，但冲突属于“主导支柱 vs 辅助维度”且未踩死成本/技术硬红线 → **主策按 `lead_pillars` 顺序强制拍板**，记录 1 份不可变 `ADR`（附败方简短备注）后关闭；
     * **出口 ③（价值观/体量/红线硬互斥 · 人类 A/B 选择题一键定调）**：若两边支柱同级死锁，或涉及“砍体量 vs 砍品质”等无客观标准答案的老板路线选择，绝不让 AI 瞎猜和稀泥——系统将堆 B 中所有此类死结（一般最多 1~2 个）**一次性打包成带清晰代价对比的 A/B 选择题**推给人类导演，人类点选后**瞬间收敛**并写入 `ADR`！
4. **第 4 步 · 主策合稿 `骨架 v1` + 四方只验 `Diff`（附 `Root` 影响面）回归锁死（`skeleton_diff.yaml`）**：
   * 主策根据堆 A、堆 B 全部已拍板的改稿清单，一次性重写产出 **`骨架 v1`** 与精简 **`Diff` 变更清单**；若本次改动触及 `Root` 全局锁或某父节点，**`$0` 代码自动附加受影响子节点的精简摘要（`blast_radius_summary`）**，防止“改了顶层却漏看子节点隐性连坐”；
   * 四位评委**不再通读全文，只读 `Diff` + 影响面摘要**，回答确定性是非题：*“你提的硬红线修好了吗？主策改稿有没有顺手把你这边弄炸？”*
   * 全员 `OK` → **骨架正式冻结为 `frozen_game_tree_skeleton.yaml`（连同权威 `symbol_registry` 与 `GDD-Mxx` 映射表一并锁定）！** 若某处改动意外引发新连锁副作用，仅针对该 1 个新冲突补跑 1 次第 3 步（最多修订至 `v2`；**若 `v2` 终检仍有未解 `HARD_CONSTRAINT`，绝不带伤强行冻结，自动强制升级走出口 ③ 由人类导演拍板或裁剪范围**）。

#### Anti-Boundary-Crossing Schemas（Step 2 版本改稿收敛）

**1. `change_proposal.yaml`（评委提交的结构化修改单）**

```yaml
schema_version: "change_proposal/v2.1"
skeleton_version: "v0"
reviewer_role: "commercial_player"        # commercial_player | narrative | tech | art
verdict: "PROPOSE_CHANGES"                # PASS | PROPOSE_CHANGES
proposals:
  - proposal_id: "CP-COM-01"
    severity: "HARD_CONSTRAINT"           # HARD_CONSTRAINT(主策无权无视) | DESIGN_SUGGESTION(主策可采纳或驳回)
    target_tree_paths: ["WORLD/Act0_Intro"] # 支持多路径或 "Root" 全局域，供血缘聚合与语义归类
    failure_reason: "前 5 分钟纯步行对话无核心交互钩子，Steam 试玩前 10 分钟流失与退款风险极高。"
    proposed_alternative: "在开场第 1 分钟插入一次 60 秒微缩版核心抉择/呈词教学局，立住核心玩法体感。"
```

**2. `conflict_resolution.yaml`（堆 B 迷你专场收敛记录）**

```yaml
schema_version: "conflict_resolution/v2.1"
conflict_id: "CONF-01"
target_tree_paths: ["WORLD/Act0_Intro"]
involved_roles: ["lead_designer", "commercial_player", "narrative"]
competing_proposals: ["CP-COM-01", "CP-NAR-02"]
exit_type: "COMPROMISE_THIRD_WAY"         # COMPROMISE_THIRD_WAY | PILLAR_WEIGHT_RULING | HUMAN_AB_CHOICE
rounds_used: 1                            # 出口①硬上限: 2
final_decision: "开局直接切入 60 秒「渡口误饮前的真假证词试探」快节奏微局，既有即时交互爽点，又自然埋下身份暴露悬念。"
all_parties_bottom_line_safe: true
adr_ref: null                             # 出口②/③必须落盘不可变 ADR-xxx.yaml
```

---

### Step 3 · 沿同一棵双主干树单遍填充（节点强解耦 + 场景两拍接力 + 整表复述）

**核心原则**：直接沿 Step 2 冻结的 `frozen_game_tree_skeleton.yaml`（含已锁定 `GDD-Mxx` 映射与 `symbol_registry` 符号签名表）下钻填肉，**绝不走第二遍**！每个树节点打开**独立一次性私有上下文**，只加载 `Root 全局锁 + 符号签名表 + 父节点摘要 + 本节点骨架`，填完立刻销毁，彻底隔绝跨节点污染与上下文爆炸；**严禁硬编码总字数**，篇幅随游玩时长与系统个数自然伸缩。

```text
frozen_game_tree_skeleton.yaml（唯一一棵树 · 全树只读 Root 锁 + 符号签名表 + GDD 映射）
├── 主干 ①：SYSTEMS/SYS-*（3A 先行并行填充 · 系统牵头 · 仅出系统规则与跨场景通用表现需求）
│    ├── SYS-01..SYS-N（ANCHOR ≤2 开 1 轮轻量微打磨；FLOW/UTILITY 快通道直写够用即止）
│    └── 主干①收口：核验 ST_*/EVT_*/IN_* 全闭合 + 产出《系统交互优先级矩阵》封死并发接缝
├── 主干 ②：WORLD/<大场景>/<小场景>（3B 再填 · 叶子并行 · 节点内「两拍接力」不开会）
│    ├── 第 1 拍：内容牵头方（叙事/美术）先写 5 行场景情绪节拍与节奏卡
│    └── 第 2 拍：其余被 needs 唤醒工种（含音频/系统挂钩）读着节拍卡并行填场景绑定型需求
├── 3B+ 文案填充（玩法/美术/音频定稿后）：叙事文案主笔统一产出角色名册与文案风格，并为每个场景补齐
│      短对白、开场简报/旁白、界面与提示文案；按现有 narrative 需求表字段并入（不改变输出格式）
├── 3C $0 Python Tree Reduce（DFS 确定性归并草稿包：MASTER_GDD + gdd_index + 4 张纯需求表）
└── 3D 四工种整表反向复述（各自通读归并后的整张纯需求表，各出 ≤150 字全局 understanding_echo）
```

1. **3A 先填主干① `SYSTEMS/SYS-*`（系统牵头 · 可真并行）**：
   * 因 `ST_* / EVT_* / IN_*` 符号名已在 Step 2 冻结，各 `SYS-*` 节点可真正安全并行，不会出现跨系统引用命名漂移；
   * **明确与 3B 的产出边界**：3A 只填齐系统 5 槽位规则（`entry_trigger / core_rules / win_exit / fail_exit / acceptance_oracle`）、`experience_intent` 与 **跨场景通用系统表现需求**（如全局状态 UI、通用反馈动效/音效），绝不重复拆分具体场景资产；
   * 系统输入推荐带向后兼容 `[IN_*]` 前缀、验收条目带 `[<REQ_ID>-ACn]` 前缀，并由各工种附可选规模提示 `size_hint`（`S | M | L`）供编排器排期；
   * `ANCHOR` 高光系统允许拉涉事工种做 **1 轮轻量微打磨**（零新增系统、零膨胀下挖出记忆点）；`FLOW / UTILITY` 直接快通道写清即止；
   * 主干①末尾核验符号字典闭合，并统一产出 **`system_interaction_matrix`** 仲裁跨系统同帧/并发冲突。
2. **3B 再填主干② `WORLD/<大场景>/<小场景>`（叶子并行 · 节点内「两拍接力」不开会）**：
   * 仅产出 **场景绑定型内容需求**（专属剧情对峙、场景立绘/背景差分、区域氛围 BGM/音效），与 3A 通用表现零重叠；
   * **两拍接力防割裂（零拉扯、不开会）**：单个场景节点内，**第 1 拍**由内容主导支柱（叙事或美术）先写 5 行极简**场景情绪节拍卡**（起承转合、情绪拐点、静默/高潮锚点）；**第 2 拍**由其余被 `needs` 开关唤醒的工种（含系统精确挂 `ST_*/EVT_*` 钩子与音频按需服务氛围）读着这 5 行节拍卡并行填肉；未勾选工种直接跳过 `$0` 并在归并时显式生成 `explicit_na_refs`。
   * **3B+ 文案填充（玩法/美术/音频定稿之后）**：由叙事文案主笔通读已定稿的系统规则、场景节拍与美术/音频需求，统一产出全局角色名册与文案风格，并为**每一个场景**补齐具体可用的短对白、开场简报/旁白、界面与提示文案；轻叙事（`LORE_LIGHT`）也要给极短文案，只是不写长对话树。文案作为现有 narrative 需求条目并入 `stage_deliverables`（含 `deliverable_spec / acceptance_criteria`），不改变四张需求表的输出格式。
   * **验收意图输出约定**：L1 四张表里的 `acceptance_criteria` 是交给 L2 翻译的「验收意图」，不是 L3 直接执行的检验标准；每条须以 `[HARD]` / `[TARGET range=min~max]` / `[ADVISORY]` 开头（可保留 `[<REQ_ID>-ACn>]` 前缀；历史无标签按 `[HARD]` 兜底），写清可观察结果与反例，不写运行命令、场景路径或测试脚本实现。L2 验收契约编译与动态调标设计见 `docs/12_20_l1_l2_l3_acceptance_contract.md`。
   * **UI 精简硬性规定**：所有工种、系统、场景与文案生成都必须遵守「玩家此刻必需的最小信息」原则——同一屏只突出一个行动焦点，能用图标/形状/短词说清就不写长句；严禁堆砌装饰性文字、设定解说、重复提示、内部术语/代号、占位词和玩家看不懂或用不上的「莫名其妙信息」；任何新增 HUD/弹层/提示/文案必须说明何时出现、玩家看到后做什么、何时消失；前摇读条、关键判定与交互热区永不被浮字/批注/印章/转场/装饰遮挡；同一时间只教一个新操作/新概念；每个界面或场景须给出信息预算（同屏元素数、文字行数/字数上限）并写成可验收标准。该规则已写入 Step 2 起草/合稿/评审、Step 3 各工种/文案与 Step 4 体验体检提示词。
3. **3C `$0` Python `Tree Reduce`（DFS 确定性归并）**：
   * 深度优先遍历整棵已填好的树，按冻结的 `GDD-Mxx` 映射表自动将 `Root` 四锁装配为四张纯需求表上栏 `global_constraints`，将全部节点增量（自动附带 `tree_path` 血缘路径与 `linked_gdd_ref`）归并进下栏 `stage_deliverables`，同时生成草稿态 `MASTER_GDD.md` 与 `gdd_index.yaml`。
4. **3D 四工种整表反向复述（`understanding_echo` 全局归位）**：
   * 归并完成后，叙事/美术/音频/程序四工种分别仅读取**自己归并后的整张纯需求表草稿**（上栏全局约束 + 下栏全部条目摘要），各输出 ≤150 字大白话 **`understanding_echo`**（*“我理解整部游戏实际玩起来的氛围感受是什么，以及我绝不会把它做成哪 2 种样子”*），彻底解决单叶子私有上下文看不到全局的视角盲区。

---

### Step 4 · 写后硬规则审计与体验体检（先自由创作、写后再查）

> 策划案确有必须回答的硬规则底线，但应作为**写后审计检查门**执行，绝不在写前预注入考纲把创作变成僵硬填空题。

#### 4A · 策划案硬规则 `$0` 机械检查（零放水）
1. **5 槽位完备性**：每个系统必须完整回答 `entry_trigger / core_rules / win_exit / fail_exit / acceptance_oracle`；
2. **零占位词扫描**：物理拦截 `TBD / TODO / 待定 / 同上 / 略`；
3. **零遗漏双向覆盖**：每条需求必须命中有效 `linked_gdd_ref`（禁偷加新玩法），且四表各自满足 `covered_gdd_ids ∪ explicit_na_ids == ALL_GDD_MODULE_IDS`（消灭静默漏项）；
4. **纯 What 词表防线**：`system_requirements.yaml` 过实现词黑名单（严禁 `Godot / Unity / Unreal / GDScript / C# / MonoBehaviour / CharacterBody2D / SceneTree / .gd / .cs / Prefab / ShaderGraph` 等任何引擎/代码后缀）；
5. **跨表闭合、首 5 分钟概念硬统计与共享实体防重造**：四表 `ST_* / EVT_*` 集合精确闭合（零悬空引用、零死事件）；统计 `onboarding_phase == first_5min` 的核心概念数严格 ≤ 3；禁止子节点重造 `Root` 共享实体。

#### 4B · 轻量体验心流、抽象层级与语义保真审计（异构单轮 · 零挑刺下限）
1. **紧松张弛心流曲线**：核查高压博弈后是否有低认知负担消化段，开局 5 分钟引导是否平滑无陡坡；
2. **焦点分级双向防线**：对 `ANCHOR` 位查 **`FLAT_DESIGN`**（防白开水教科书写法，在零涨体量下逼出微精彩）；对 `FLOW / UTILITY` 位查 **`OVER_DESIGNED`**（防瞎抖机灵毁心流）；
3. **纯 What 抽象层级复核**：弥补词表黑名单盲区，检查系统表是否变相规定了内部代码架构（如“用单例事件总线/协程轮询”），确保只描述外部可观测行为；
4. **语义保真与反割裂校验**：将 3D 产出的 4 张整表 `understanding_echo` 与 `MASTER_GDD` 体验意图并排比对，核查叙事/世界观与玩法、美术、音频在落盘需求中是否一致，并对照外部 `Canon Registry` 防吃书；
5. **`GOLDEN_SPARK` 物理旁路**：审计或填肉过程中冒出的**超体量惊艳好点子**，严禁回灌逼正文膨胀，物理旁路置顶写入 `memory/ideas_backlog.md`（标明体量代价）留待人类终审决定。

> **定向补丁闭环与熔断上限**：仅当 4A 或 4B 发现**真实缺失或客观冲突**时，精准回跳 Step 3 对**涉事单个树节点**打补丁并重跑 `Tree Reduce` + 受影响工种的 `understanding_echo`，**绝不整篇推倒重写**！若某次补丁触及 `ST_* / EVT_* / IN_*` 签名，强制联动重审所有引用该符号的消费节点；**自动定向补丁硬上限为 2 轮**，超限立即熔断并在 Step 5A 标红交由人类导演直接拍板。

---

### Step 5 · 人类导演终审交付 & 树快照/外部记忆写回

1. **5A 人类导演终审首屏**：一屏集中呈现 ① 商业定位、世界观钩子与核心体验承诺；② 四工种整表 3 句 `understanding_echo` 同屏对照；③ 本轮关键跨部门权衡、`ADR` 裁决摘要及（若有）Step 4 熔断待裁事项；④ 置顶 `GOLDEN_SPARK` 彩蛋是否破格纳入。支持指定任意 `tree_path` 节点定向微调。
2. **5B 冻结签发 `Handoff Bundle` → Layer 2 编排层**：导演签字后，代码原子生成符合 [layer1_to_orchestrator_contract.md](layer1_to_orchestrator_contract.md)（**100% 向后兼容 `v1.2`**）的冻结交接包，**强制将全部 `memory/adr/*.yaml` 与 `references/*` 纳入 `manifest.files`**，并按统一规范（文本归一化 `UTF-8 无 BOM + LF`，`sorted(f"{path}:{sha256}")` 换行拼接）计算逐文件与包级 `canonical_sha256`。
3. **5C 内部树快照持久化 & 外部长期记忆写回**：
   * 在第一层私有工作目录 **`.deliberation/<project_id>/<spec_version>/`** 持久化本版 `step0_boundary.yaml`、`frozen_game_tree_skeleton.yaml` 与全部树节点源 YAML（**不混入下游 `handoff/` 包**，专供后续 Delta RFC 精确定位节点重跑）；
   * 自动增量写入 `canon_registry.yaml`，归档本轮所有不可变 `ADR`，沉淀验证有效的切入角度词卡，供后续章节或跨项目复用。

---

## 五、协议级硬禁令清单（Hard Prohibitions）

1. **严禁无休止自由群聊与“吵累了停表”**：所有骨架评审必须走结构化修改单 + 路径血缘/语义分拣 + 3 条死出口 + `Diff` 验收；禁止把无关部门拉进大锅炖群聊；`v2` 仍踩硬红线必交人类裁决，严禁带伤静默冻结。
2. **严禁主策无视 `HARD_CONSTRAINT` 硬红线，也严禁非阻塞灵感回灌正文**：硬红线必须改稿或升级堆 B 解决；被驳回的 `DESIGN_SUGGESTION` 与超体量 `GOLDEN_SPARK` 物理剥离进 `ideas_backlog.md`。
3. **严禁写前预注入死考纲或标杆样板**：保持创作锋芒与多样性，必答规则统一放到 Step 4 写后硬规则审计执行。
4. **严禁双主干树走两遍或硬编码 GDD 字数**：全流程只有一棵唯一双主干树，篇幅随流程与系统个数自然伸缩。
5. **严禁全自动盲选创意牌或强缝不兼容卡牌**：Step 1C 必由人类挑牌；Step 1D 任一对 `INCOMPATIBLE` 物理硬打回。
6. **轻叙事不等于没有文案**：叙事常驻但严格受 `narrative_weight_tier` 约束，玩法主导项目严禁硬加长过场与对话树；但仍须在 Step 3B+ 产出可用的角色名册、极短对白/旁白与界面提示文案。
7. **严禁复活“圣经”长文或在需求表中夹带任何 How 实现细节**：`system_requirements.yaml` 必须 100% 通过实现词黑名单与纯 What 抽象层复核。
8. **严禁 UI 信息堆砌与莫名其妙信息**：玩家可见界面/文案只保留当下判断与行动必需的最小信息；不得出现无来源、无用途、玩家看不懂的文案、装饰性文字或堆叠提示，关键判定/读条不得被浮字/批注/印章/转场/装饰遮挡，每个界面/场景必须给出信息预算与可验收的精简标准（详见 `docs/layer1_to_orchestrator_contract.md` 与 `docs/12_20_l1_l2_l3_acceptance_contract.md`）。

---

## 六、长期大项目增量演进重入机制（Delta RFC）

当项目进入长周期多章节研发，或下游编排器在**试玩反馈、视觉首帧验收、范围裁剪**中需要修改需求时，讨论层通过 **Delta RFC 模式** 轻量重入，绝不推翻既有资产重来：

1. **输入触发**：接收下游提交的 `change_request.yaml`（标明 `base_spec_version`、受影响节点/需求 ID 与变更诉求），同时加载第一层私有树快照 **`.deliberation/<project_id>/<base_spec_version>/`** 与外部记忆层（`canon_registry.yaml`、历史 `ADR` 与旧版冻结交接包）；
2. **按变更级别自动路由**：
   * **Tier A · 局部口径 / 验收 / 数值补清**：直接跳过 Step 0~2，基于树快照精确定位受影响树节点在 Step 3 局部修订 → 重跑 `$0 Tree Reduce`、受影响工种 `understanding_echo` 与 Step 4 审计；
   * **Tier B · 新章节内容扩充 / 局部机制微调**：走轻量 Step 0（核对既有边界与 `Canon`）→ Step 1 针对新章节抽卡融合 → Step 2/3 仅向原树增量挂载新子树节点（不动既有 `Root` 全局锁）；
   * **Tier C · 顶层玩法 / 核心支柱变更**：全链路重跑 Step 0~5，强制核查与历史 `ADR` 的冲突并追加新 `ADR` 声明废止旧决议；
3. **确定性升版与脚本算 Diff**：签发新版本号交接包（如 `v1.0.0 → v1.1.0`，携带 `parent_version`）并归档新版 `.deliberation/` 树快照；**由 `$0` Python 确定性对比新旧两版冻结包的四张纯需求表与上栏哈希，自动生成 `diff_summary.yaml`**（100% 精准输出 `added_ids / modified_ids / deprecated_ids / unchanged_ids / global_constraints_changed`，杜绝 LLM 漏标），让第二层编排器直接执行 DAG 增量标脏重排，100% 保留未受影响的已完成下游任务。

# 游策工作台 · UI 设计与视觉统一规范（唯一强制标准）

> **状态**：强制生效（Single Source of Truth）
> **视觉基准**：严格以第一层（L1 `deliberation_frontend/styles.css`）「**沉静卡牌桌（Quiet Card Table）**」视觉系统与 `studio_frontend/theme.css` 统一底座为准。
> **适用范围**：Studio 外壳（`studio_frontend/`）、L1 策划构思（`deliberation_frontend/`）、L2 制作排程与架构画布（`frontend/`）、L3 执行产出与试玩窗（`frontend/execution.js`、`screen.*`）及未来新增的任何前端页面。
> **协同参考**：交互重设计背景见 [`docs/12_28_ui_redesign_plan.md`](./12_28_ui_redesign_plan.md)；代码与目录归属规矩见 [`AGENTS.md`](../AGENTS.md) §4.1 / §4.3 / §4.7。

---

## 一、核心产品原则（全站信息预算）

全站界面**只优先呈现以下 4 项核心信息**，其余工程细节一律折叠收起，绝不挤占主屏视觉注意力：

1. **实时总进度 + 谁在干活**
   - 任意时刻必须能一眼看到：`已完成 X / Y 组`（或当前阶段进度条）+ **当前具体执行对象**（模块中文名 + 工种/角色显示名，**由后端动态数据驱动，严禁前端硬编码角色数量**）。
2. **待处理 / 人工审核即时弹窗**
   - 只要出现人工关口（G1 技术栈、G2 验收场景、G4 封版）、待人工审核实物、模型降级/停机或阻塞，**立刻通过置顶行动条 + 全局居中大弹窗 `#studio-attention-modal` 提示**；没有待办时完全隐藏，零干扰。
3. **全局流程规划（L2 核心看点）**
   - 清晰展现「任务组之间的依赖、结合、联调与合流」全局拓扑，明确区分「任务组节点」与「Agent 角色槽位」。
4. **实时游戏试玩与实物直览（L3 核心看点）**
   - 常驻纯净试玩窗（HTML / Godot Web 整包可交互）与美术/音频/代码实物预览画廊；人打开能玩、看得见实物、能按清单拍板，才算完成。

### 绝对底线（信息诚实与人话表达）
- **零裸抛内部符号**：主界面禁止直接展示原始 JSON、代码堆栈、内部状态枚举（如 `PENDING_GOD`、`TECH_REJECTED`）、`manifest_sha256`、`exec-protocol/v2`、`TG-BOOTSTRAP-TECH` 或底层报错码；工程标识符统一收进 `<details>` 折叠区。
- **零假绿灯状态**：只有在真实任务运行中（`active_job_id != null` 或 L3 正在生产）才能显示绿色呼吸态「AI 工作中」；待选技术栈、待批准考卷、已批准未派发、过期 `RUNNING` **绝不得显示为绿灯运行态**。
- **错误与降级常驻可关**：API 401/429/超时、后端离线、模型回退（如 `deterministic_fallback`）必须常驻在顶部横幅或带 `×` 的错误 toast 中，**严禁几秒后自动销毁**。

---

## 二、色彩与视觉 Token 标准表

以下为全站唯一标准 `:root` Token 定义（以 `deliberation_frontend/styles.css` 为主基准，合并 `studio_frontend/theme.css` 与 `frontend/styles.css` 中被跨层复用的稳定辅助变量）。**所有新增与修改样式必须引用 CSS 变量，禁止直接书写对应 hex 值。**

### 2.1 可直接复制的权威 `:root` 变量块

```css
:root {
  color-scheme: dark;

  /* ── 画布背景（深炭静底径向渐变） ── */
  --bg-center: #191b1f;
  --bg-mid: #111215;
  --bg-edge: #0c0d0f;
  --bg-bar: #101114;              /* Studio 顶栏底色 */

  /* ── 卡片与表面层级（从深到浅） ── */
  --surface-well: #111216;        /* 输入框 / 凹陷槽 / 代码块 / 内嵌清单底 */
  --surface: #17191d;             /* 标准卡片底 / 弹层底 */
  --surface-top: #1e2026;         /* 卡片顶部微亮渐变起点 */
  --surface-elevated: #23262d;    /* 激活态分段按钮 / 悬停浮起卡片 */

  /* ── 边框与牌面内框细线 ── */
  --border: rgba(255, 255, 255, 0.085);
  --border-strong: rgba(255, 255, 255, 0.165);
  --inner-frame: rgba(255, 255, 255, 0.042);

  /* ── 文字层级（暖白象牙 → 暖灰） ── */
  --text: #f2efe8;                /* 主标题 / 核心正文 */
  --text-sub: #d6d3cb;            /* 次要正文 / 按钮常规文字 */
  --text-dim: #b4b2aa;            /* 说明文字 / 表格次级标签 */
  --text-muted: #9e9c94;          /* 辅助提示 / 副标题（取 L1 #a19f97 与 Studio #98968e 中间可读值；目标统一 #a19f97） */
  --text-faint: #78766f;          /* 弱化占位 / 分隔符 / 禁用前辅助字 */

  /* ── 唯一主强调色：哑光香槟金 ── */
  --gold: #d4b475;
  --gold-bright: #e5ca93;
  --gold-soft: rgba(212, 180, 117, 0.13);
  --gold-border: rgba(212, 180, 117, 0.68);
  --gold-border-soft: rgba(212, 180, 117, 0.34);
  --gold-frame: rgba(212, 180, 117, 0.20);
  --gold-ink: #151412;            /* 金色实底按钮上的深色文字（保证高对比度） */

  /* ── 语义状态色（低饱和克制哑光） ── */
  --ok: #6cb88c;                  /* 进行中呼吸灯 / 已完成 / 通过 */
  --ok-text: #96ddb3;             /* 深底绿字高亮 */
  --ok-soft: rgba(108, 184, 140, 0.13);

  --warn: #cfa058;                /* 降级告警 / 待复核 / 风险提示 */
  --warn-text: #f0c97e;           /* 深底琥珀字高亮 */
  --warn-soft: rgba(207, 160, 88, 0.13);

  --danger: #c45a45;              /* 异常 / 阻塞 / 退回 / 硬门失败 */
  --danger-text: #f0a695;         /* 深底朱红字高亮 */
  --danger-soft: rgba(196, 90, 69, 0.15);

  /* ── 低饱和辅助色（排队 / 联调 / 仲裁） ── */
  --steel: #7ba1b7;               /* 排队中 / 派发线 / CLI 标签 */
  --steel-text: #a7cce2;
  --steel-soft: rgba(123, 161, 183, 0.14);

  --celadon: #6ca69e;             /* 待验证 / 模块结合线 / 接缝检查 */
  --celadon-text: #a9ded6;
  --celadon-soft: rgba(108, 166, 158, 0.14);

  --plum: #b18eb8;                /* 待人工裁决 / 仲裁线 */
  --plum-text: #d3b8d9;
  --plum-soft: rgba(177, 142, 184, 0.15);

  /* ── L1 四大游戏维度色标（叙事金 / 玩法青 / 美术朱红 / 音频暮紫） ── */
  --p-narrative: #d4b475;
  --p-narrative-soft: rgba(212, 180, 117, 0.13);
  --p-narrative-border: rgba(212, 180, 117, 0.48);

  --p-gameplay: #63b8ad;
  --p-gameplay-soft: rgba(99, 184, 173, 0.13);
  --p-gameplay-border: rgba(99, 184, 173, 0.50);

  --p-art: #d6816f;
  --p-art-soft: rgba(214, 129, 111, 0.13);
  --p-art-border: rgba(214, 129, 111, 0.50);

  --p-audio: #9f90db;
  --p-audio-soft: rgba(159, 144, 219, 0.14);
  --p-audio-border: rgba(159, 144, 219, 0.52);

  /* ── 圆角体系 ── */
  --radius-card: 16px;            /* 一级实体卡牌 / 居中弹窗 */
  --radius-panel: 14px;           /* 二级面板 / 抽屉内分组卡 */
  --radius-control: 12px;         /* 大输入框 / 行动条 / 画布容器 */
  --radius-btn: 10px;             /* 主按钮 / 次按钮 / 表单控件 */
  --radius-chip: 8px;             /* 小按钮 / 下拉项 / 媒体缩略卡 */
  --radius-pill: 999px;           /* 徽章 / 进度条 / 滚动条滑块 */

  /* ── 字体栈 ── */
  --font-sans: "Noto Sans SC", "PingFang SC", "DengXian", "Microsoft YaHei UI", sans-serif;
  --font-mono: "JetBrains Mono", "Cascadia Code", Consolas, monospace;

  /* ── 阴影体系 ── */
  --shadow-card: 0 14px 34px rgba(0, 0, 0, 0.42), 0 1px 0 rgba(255, 255, 255, 0.045) inset;
  --shadow-card-hover: 0 22px 44px rgba(0, 0, 0, 0.52), 0 1px 0 rgba(255, 255, 255, 0.065) inset;
  --shadow-modal: 0 24px 72px rgba(0, 0, 0, 0.68);
  --shadow-gold-glow: 0 8px 24px rgba(212, 180, 117, 0.22);

  /* ── 动效缓动 ── */
  --ease-out: cubic-bezier(0.23, 1, 0.32, 1);
  --ease-card: cubic-bezier(0.22, 1, 0.36, 1);
}
```

### 2.2 背景、滚动条与文本选区基线

```css
html, body {
  background: radial-gradient(
    ellipse 74% 60% at 50% 38%,
    var(--bg-center) 0%,
    var(--bg-mid) 68%,
    var(--bg-edge) 100%
  );
  background-color: var(--bg-edge);
  background-attachment: fixed;
  color: var(--text);
  font-family: var(--font-sans);
  font-size: 13.5px;
  line-height: 1.65;
  -webkit-font-smoothing: antialiased;
}

/* 统一暗色极细滚动条，替代系统默认亮条 */
* {
  scrollbar-width: thin;
  scrollbar-color: rgba(255, 255, 255, 0.14) transparent;
}
::-webkit-scrollbar { width: 6px; height: 6px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.14); border-radius: var(--radius-pill); }
::-webkit-scrollbar-thumb:hover { background: rgba(212, 180, 117, 0.36); }

::selection {
  background: rgba(212, 180, 117, 0.28);
  color: var(--text);
}

:focus-visible {
  outline: 1.5px solid var(--gold-border);
  outline-offset: 2px;
}
```

> **说明**：`--text-muted` 最终对齐目标取 L1 基准 **`#a19f97`**（见第六节漂移审查清单）。上面变量块中的 `--ok-text` / `--warn-text` / `--danger-text` / `--steel-text` / `--celadon-text` / `--plum-text` 专门用于收编当前散落在三份 CSS 里的 30+ 个近似手写浅色 hex（如 `#9be0b8`、`#96ddb3`、`#96d6b0`、`#f0a695`、`#f4aea0`、`#eb9d8f` 等）。

### 2.3 字号、间距与 `z-index` 分层表

| 类别 | 规范值 | 适用场景 |
| :--- | :--- | :--- |
| **页面 / 舞台主标题** | `20px–21px` / `font-weight: 500–600` / `letter-spacing: 0.05em` | L1 `.stage-bar h2`、独立面板主标题 |
| **弹窗 / 抽屉标题** | `16px` / `font-weight: 600–700` | `#studio-attention-modal`、`.modal-head h3`、`.drawer-head h3` |
| **卡片 / 区块标题** | `14px` / `font-weight: 600` | `.sp-card-title`、待审分组标题、DAG 节点主标题（`12.5–13px`） |
| **正文基准** | `13px–13.5px` / `line-height: 1.65` | 常规说明、表单、卡片内容 |
| **紧凑标签 / 按钮** | `12px–12.5px` | `.quiet-btn`、`.studio-btn`、顶部状态条文字 |
| **辅助元数据 / 徽章** | `11px–11.5px`（等宽数字加 `font-variant-numeric: tabular-nums`） | `.pill`、进度分数、时间戳、`.wf-node-code` |
| **最小可读下限** | **`10.5px`**（常规文字禁止小于 `10.5px`；仅 DAG 极紧凑角标允许 `10px`） | 禁止再出现 `8.5px`、`9px`、`9.5px`、`9.8px` |
| **间距步进** | `4 / 6 / 8 / 12 / 16 / 20 / 24px`（外层舞台 padding：`20px 34px`；Studio 内嵌：`10px 14px`） | 禁止随意写奇偶杂值（如 `13px`、`17px`、`19px`） |
| **`z-index` 分层** | 画布底层 `0–9` → 吸顶工具栏 `15` → 中心覆盖面板 `30` → 顶部实时条 `45` → 顶栏 `50` → 下拉/悬浮菜单 `60–80` → Toast `120` → 常规模态框 `800` → 全局停机/待审大弹窗 `900` → 顶部细加载条 `9999` | 全站严格分层，避免弹窗被遮挡 |

### 2.4 标准实体卡牌基类（`.game-card`）

```css
.game-card {
  position: relative;
  border-radius: var(--radius-card);
  background: linear-gradient(175deg, var(--surface-top) 0%, var(--surface) 100%);
  border: 1px solid var(--border);
  box-shadow: var(--shadow-card);
  overflow: hidden;
  transition:
    transform 0.22s var(--ease-card),
    border-color 0.2s ease,
    box-shadow 0.22s ease;
}
.game-card::after {
  content: "";
  position: absolute;
  inset: 6px;
  border-radius: 11px;
  border: 1px solid var(--inner-frame);
  pointer-events: none;
}
.game-card.gold-card {
  border-color: var(--gold-border-soft);
}
.game-card.gold-card::after {
  border-color: var(--gold-frame);
}
```

---

## 三、三层布局与跨层状态契约

### 3.1 Studio 外壳（唯一顶栏 + 实时条 + 全局大弹窗）

Studio 外壳（`studio_frontend/index.html`）是用户进入三层的唯一外框，结构自上而下严格固定为：

1. **顶部导航栏 `.studio-bar`（高度 `52px`）**：左（品牌 + 项目胶囊）· 中（`01 策划构思 → 02 制作排程 → 03 执行产出` 切换与一键交接桥）· 右（模型中心 / 引擎 / 全部项目）。
2. **跨层常驻顶部实时条 `#studio-live-strip`**：
   - 在 L2 与 L3 视图同步常驻，单一事实源驱动（严禁各 iframe 各自维护一套相互打架的状态条）。
   - 左侧：`.sls-progress-wrap`（`已完成 X / Y 组` + `.sls-track > .sls-fill` 进度条）+ `.sls-state-pill`（五态之一，见下表）。
   - 右侧：`.sls-actions`（存在待办/阻塞时显示 `.sls-cta-attn` 或 `.sls-cta-attn.is-danger` 一键拉起大弹窗；无待办时不渲染 CTA）。
   - 外框状态类：`.is-working`（绿底微光）、`.is-attention`（金底高亮）、`.is-blocked`（朱红底高亮）、默认空闲（中性深炭）。
3. **主舞台 `.studio-stage`**：占满剩余视口高度，内嵌三个 `iframe` 与中心面板（模型中心 / 引擎插件中心）。
4. **全局停机 / 待审大弹窗 `#studio-attention-modal`**：
   - 容器：`.studio-attn-backdrop`（`z-index: 900`，深暗遮罩 + `backdrop-filter: blur(6px)`）> `.studio-attn-card`（`width: min(860px, 95vw); max-height: 88vh`，待审态金边框，阻塞/失败态 `.is-danger` 朱红边框）。
   - 只要项目在**任意层**出现以下任一事件，立即弹出（允许暂收，但在顶部 `#studio-live-strip` 保留醒目重开入口）：
     - 人工审核待办（代码/美术/音频实物预览 + 勾选验收清单）
     - G1 / G2 / G4 人工关口待拍板
     - 模型 401/429/超时或建图降级需要换健康模型
     - 组返工/阻塞需人介入决策

> **内嵌适配契约**：当页面运行在 Studio iframe 内（`body.in-studio`）时，子层必须隐藏重复顶栏与重复 KPI 卡片（如 L2 已执行 `body.in-studio .kpi-strip { display: none !important; }`、`body.in-studio.execution-only .topbar { display: none !important; }`），把 100% 视口空间让给 DAG 画布与实时试玩窗。

### 3.2 L1 策划构思（`deliberation_frontend/`）

- **单屏舒展、牌桌居中**：最大宽度 `1360px`，无侧栏噪音；顶栏内嵌步骤导航（`Step 0 → Step 5`）与按需打开的「设计图 / 我想说 / 讨论实况 / 项目记录」。
- **Step 0 立项必含「项目规定时间 / 目标时长」与载体选择**：
  - 灵感入口卡片中显式包含 **目标单局时长 / 项目规定时间**（例如 `1 分钟 / 3 分钟 / 5 分钟 / 自定义`，对应字段 `run_duration_cap` 等），并与对标参考作、锁定画风一起形成可编辑的「硬条件确认条」；
  - 锁定后在 Step 1–Step 5 顶部固定回显，后续步骤只能细化，绝不推翻改画风或超标改时长；
  - 提供显式「构思模式」双选卡（按原设细化 / 多角度发散）与目标载体选择卡（HTML5 / Godot 4 / 稍后定）。
- **Step 2 首屏置顶体验流程**：4 拍横向体验条（开局 3 秒 → 核心操作与反馈 → 爽点/风险抉择 → 结算与重开动机）+ 争议点支持「直接采用这一方 / 自写定案 / AI 折中 / 串行排队」。
- **Step 3 进度透明**：用具体分模块子任务进度条替代笼统「并行撰写中…」，单模型 401/429/降级切换即时可见。

### 3.3 L2 制作排程与全局流程（`frontend/`）

- **全宽横向可拖动竖列 DAG 画布**（`.wf-canvas-viewport`）：
  - 点阵深炭背景（`#13151a → #0e1014`），支持鼠标拖拽平移（`grab` / `grabbing`）、滚轮缩放、节点筛选、连线高亮血缘追踪、模块折叠/展开；
  - 左→右竖列排布，清晰分层：派发入口 → 模块任务组竖列 → 联调/接缝节点（`XINTEG`）→ 运行时合流 → 最终交付产物终点卡；
  - 连线类型语义统一：派发 `--steel`、硬依赖 `--gold`、结合/契约 `--celadon`、仲裁 `--plum`、合流 `--ok`、交付 `--gold-bright`；
  - 节点详情精简沉底或按需抽屉展开，**主屏严禁平铺 28 条二级依赖阻塞列表**（统一折叠进「查看底层依赖详情」）。
- **统一置顶行动条 `#l2-action-bar`**：在主屏最上方用唯一高亮卡片说明当前唯一根因与唯一主按钮（G1 选栈 / G2 批考卷 / 建图降级重画），绝不把关口藏进右侧栏 tab。
- **DAG 与全站统一五态强对比动效规范**（强制消除「工作中用金、待审核不区分」的语义冲突）：

| 标准五态 | 统一语义类名 | 主色（与 `#studio-live-strip` 严格一致） | 边框 / 左侧色条 | 动效规范 | 文案示例 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. 空闲 / 排队中** | `.is-idle` / `.bk-queued` | `--steel`（排队） / `--text-faint`（未开始） | `3px solid var(--steel)`，弱阴影 | **静止无动画**（低对比） | `等待前置` / `空闲待操作` |
| **2. AI 工作中** | `.is-working` / `.bk-running` | **`--ok`**（绿呼吸灯） | `3px solid var(--ok)` + 淡绿外发光 | **呼吸脉冲圆点** `@keyframes sls-blink 1.5s infinite` + 卡片外框柔和呼吸 | `AI 工作中 · 3/10` |
| **3. 待你决定 / 待审核** | `.is-attention` / `.bk-attention` | **`--gold-bright`**（哑光香槟金高亮） | `3px solid var(--gold-bright)` + 金色外框高亮 | **温和金色脉冲边框**（2.4s 缓动）+ 顶部置顶提示 | `待你批准考卷` / `待人工审核` |
| **4. 已完成 / 已通过** | `.is-done` / `.bk-resolved` | `--ok`（实心稳态绿，**无闪烁**） | `3px solid var(--ok)`，无呼吸光晕 | **静止稳态**，实心绿圆点 | `已通过` / `已合流` |
| **5. 异常 / 阻塞 / 降级** | `.is-blocked` / `.bk-blocked` | `--danger`（朱红）/ `--warn`（降级琥珀） | `3px solid var(--danger)` + 淡红底纹 | **常驻强对比**（禁用自动消失，不闪烁刺眼） | `已阻塞` / `模型降级` |

可直接复用的五态动效 CSS：

```css
@keyframes sePulseDot {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.35; transform: scale(0.9); }
}
@keyframes seAttentionGlow {
  0%, 100% { box-shadow: 0 10px 24px rgba(0, 0, 0, 0.34), 0 0 0 1px rgba(229, 202, 147, 0.45); }
  50% { box-shadow: 0 10px 26px rgba(0, 0, 0, 0.38), 0 0 0 3px rgba(212, 180, 117, 0.28); }
}

.wf-node.bk-queued    { border-left: 3px solid var(--steel); }
.wf-node.bk-running   { border-left: 3px solid var(--ok); box-shadow: 0 10px 24px rgba(0, 0, 0, 0.34), 0 0 0 1px rgba(108, 184, 140, 0.38); }
.wf-node.bk-attention { border-left: 3px solid var(--gold-bright); border-color: var(--gold-border); animation: seAttentionGlow 2.4s ease-in-out infinite; }
.wf-node.bk-resolved  { border-left: 3px solid var(--ok); opacity: 0.94; }
.wf-node.bk-blocked   { border-left: 3px solid var(--danger); background: linear-gradient(175deg, rgba(196, 90, 69, 0.14) 0%, var(--surface) 100%); }

.bk-dot.bk-running {
  background: var(--ok);
  box-shadow: 0 0 0 3px rgba(108, 184, 140, 0.25);
  animation: sePulseDot 1.5s ease-in-out infinite;
}
```

### 3.4 L3 执行产出（`frontend/execution.js`）

- **纯净试玩窗优先**：进入 L3 时优先直达当前总工程实时试玩窗（或最近可玩归档包），提供一键「刷新试玩画面」与清晰的空态指引（「当前项目尚未生成可试玩的 HTML 画面…产出 `index.html` 后这里会自动显示可交互画面」）。
- **实物直览画廊**：使用统一网格（`grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 10px;`），卡片深底 `var(--surface-well)`、边框 `var(--border)`、图片 `object-fit: contain` 不裁切关键画面，点击在新标签页查看原图/原文件。
- **人工检验与待审区并列**：待审核项用金框置顶卡片呈现（对照验收清单看实物后直接「批准通过」或填写反馈「退回修改」），工程详情折叠在底部。

### 3.5 跨层 L2/L3 多 Agent 实时实况聊天室（`#agent-chat-shell`）

将 L1「沉静牌桌」右下角浮窗（`#chat-shell`）延伸至 Studio 外壳的 L2（制作排程）与 L3（执行产出），让用户直观看到多个 AI Agent 的接单、交接、审校、自动修复与合流实况。

- **模块与挂载**：`studio_frontend/agent_chat.js`（自包含，不入侵 `studio_frontend/app.js`）+ `studio_frontend/index.html`（`#agent-chat-shell`）+ `studio_frontend/styles.css`（复用 L1 `.chat-*` 类名与 `livePulse` / `bubblePop` / `dotBounce` 动效，层级 `z-index: 65`，低于 Toast `120` 与全局弹窗 `900`）。
- **显隐规则**：仅在 Studio 当前视图为 `orchestrator`（L2）或 `execution`（L3）、存在激活项目且未打开中心遮罩面板（`#panel-models` / `#panel-plugins`）时显示；在 L1（`deliberation`）自动隐藏，避免与 L1 原生 `#chat-shell` 重叠。
- **真实数据驱动（零假消息 / 零硬编码花名册）**：
  - 角色花名册 `#agent-chat-roster` 仅由真实事件记录与 `GET /execution/api/projects/<pid>/live-status` 的 `executing[]` 动态生成。
  - 历史气泡增量拉取自 `GET /execution/api/projects/<pid>/execution/events?since_seq=<cursor>` 与 `GET /orchestrator/api/projects/<pid>/events?since_seq=<cursor>`；所有消息经纯函数翻译为中文人话，严格过滤高频噪声与裸抛内部枚举/哈希/堆栈。
- **五态对齐**：正在执行中的任务在 `#agent-chat-roster` 与 `#agent-chat-feed` 底部以 `.typing` 绿色呼吸气泡（`--ok` / `--ok-text` / `--ok-soft` + `.chat-typing-dots`）同步呈现，与 `#studio-live-strip.is-working` 语义一致；Toast 容器 `.studio-toast-root` 抬升至 `bottom: 72px` 避让悬浮胶囊。

---

## 四、组件规范

### 4.1 按钮分级（严格四级，禁止页面内随意混造样式）

```css
/* 一级主操作按钮（每屏最多 1 个视觉焦点） */
.primary-btn {
  background: linear-gradient(180deg, var(--gold-bright) 0%, var(--gold) 100%);
  color: var(--gold-ink);
  border: 1px solid var(--gold-bright);
  border-radius: var(--radius-btn);
  padding: 9px 20px;
  font-family: var(--font-sans);
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.06em;
  cursor: pointer;
  white-space: nowrap;
  transition: transform 0.16s ease, filter 0.16s ease, box-shadow 0.2s ease;
}
.primary-btn:hover:not(:disabled) {
  filter: brightness(1.06);
  transform: translateY(-1px);
  box-shadow: var(--shadow-gold-glow);
}
.primary-btn:disabled { opacity: 0.38; cursor: not-allowed; }

/* 二级克制工具按钮（顶栏 / 卡片次要动作） */
.quiet-btn {
  background: rgba(255, 255, 255, 0.025);
  border: 1px solid var(--border);
  color: var(--text-sub);
  border-radius: var(--radius-btn);
  padding: 6px 13px;
  font-family: var(--font-sans);
  font-size: 12px;
  letter-spacing: 0.04em;
  cursor: pointer;
  white-space: nowrap;
  transition: border-color 0.18s ease, background 0.18s ease, color 0.18s ease;
}
.quiet-btn:hover:not(:disabled) {
  border-color: var(--border-strong);
  color: var(--text);
  background: rgba(255, 255, 255, 0.05);
}
.quiet-btn.gold-outline { border-color: var(--gold-border-soft); color: var(--gold); background: var(--gold-soft); }
.quiet-btn.danger-outline { border-color: rgba(196, 90, 69, 0.45); color: var(--danger-text); background: var(--danger-soft); }

/* 三级幽灵按钮（取消 / 暂不处理 / 重置） */
.ghost-btn {
  background: transparent;
  border: 1px solid var(--border);
  color: var(--text-muted);
  border-radius: var(--radius-btn);
  padding: 7px 15px;
  font-family: var(--font-sans);
  font-size: 12.5px;
  cursor: pointer;
}
.ghost-btn:hover:not(:disabled) { border-color: var(--border-strong); color: var(--text); }

/* 弹窗 / 顶部实时条唯一强 CTA（高优先级待办 / 故障处置） */
.sls-cta-attn {
  border: 1px solid var(--gold-bright);
  background: linear-gradient(180deg, var(--gold-bright) 0%, var(--gold) 100%);
  color: var(--gold-ink);
  font-family: var(--font-sans);
  font-size: 12px;
  font-weight: 700;
  padding: 6px 14px;
  border-radius: var(--radius-chip);
  cursor: pointer;
  box-shadow: 0 2px 12px rgba(212, 180, 117, 0.32);
}
.sls-cta-attn.is-danger {
  border-color: var(--danger-text);
  background: linear-gradient(180deg, #d86b55 0%, var(--danger) 100%);
  color: #ffffff;
  box-shadow: 0 2px 12px rgba(196, 90, 69, 0.38);
}
```

### 4.2 状态徽章（Pill / Badge）

统一胶囊规范：`border-radius: var(--radius-pill); padding: 2px 9px; font-size: 11px; font-weight: 500; border: 1px solid; white-space: nowrap;`

| 徽章语义 | 背景 | 边框 | 文字色 | 备注 |
| :--- | :--- | :--- | :--- | :--- |
| `空闲 / 未开始` | `rgba(255,255,255,0.05)` | `var(--border)` | `var(--text-muted)` | 静止 |
| `排队中` | `var(--steel-soft)` | `rgba(123,161,183,0.34)` | `var(--steel-text)` | 静止 |
| `AI 工作中` | `var(--ok-soft)` | `rgba(108,184,140,0.45)` | `var(--ok-text)` | **前置呼吸绿点** |
| `待你决定 / 待审` | `var(--gold-soft)` | `var(--gold-border)` | `var(--gold-bright)` | 金框高亮 |
| `已完成 / 通过` | `var(--ok-soft)` | `rgba(108,184,140,0.38)` | `var(--ok-text)` | 实心绿点 |
| `降级 / 警告` | `var(--warn-soft)` | `rgba(207,160,88,0.45)` | `var(--warn-text)` | 常驻不消失 |
| `异常 / 阻塞 / [HARD]` | `var(--danger-soft)` | `rgba(196,90,69,0.55)` | `var(--danger-text)` | 常驻不消失 |
| `待裁决 / 仲裁` | `var(--plum-soft)` | `rgba(177,142,184,0.48)` | `var(--plum-text)` | 静止 |
| `联调 / 接缝 / [ADVISORY]` | `var(--celadon-soft)` | `rgba(108,166,158,0.45)` | `var(--celadon-text)` | 静止 |

### 4.3 人工审核清单卡片必备元素

无论是 `#studio-attention-modal` 还是 L3 页面内待审卡，凡要求人类「批准 / 退回」的审核卡片必须齐备以下 **6 项元素**：

1. **明确标题与数量**：中文模块名 + 产出类型 + 当前待审总数（例如：`◈ 待你审核（3 项）— 对照清单看实物后决定通过或退回`）。
2. **逐条可勾选验收清单**（`.studio-attn-checklist`）：用人话写清「考什么 / 怎么赢 / 怎么输」，标明强度 `[HARD]` / `[TARGET]` / `[ADVISORY]`，用户可逐条打勾核对。
3. **实物直览区**（`.studio-attn-media-grid`）：美术图、音频播放器、HTML/Godot 试玩链接或核心效果截图，允许点开原件。
4. **意见 / 退回原因输入框**（`.studio-attn-input`）：退回修改时必填人话修改意见。
5. **清晰二元动作区**：`批准通过`（`.sls-cta-attn`）与 `退回修改`（`.quiet-btn.danger-outline`），禁用模糊标签如「确定 / 提交」。
6. **默认折叠的工程详情**（`<details>`）：任务 ID、Git 提交树、文件清单、`sha256` 摘要、原始 JSON 或校验回执一律收进折叠区。

### 4.4 报错翻译与折叠工程细节规范

所有报错提示（横幅 `.err-banner` / `.warn-banner` 或 `.toast.err`）必须采用**三段式结构**：

```html
<div class="err-banner" role="alert">
  <div class="err-summary">
    <strong>架构图生成失败：当前模型密钥无效（401），已临时切回规则建图。</strong>
    <span class="err-hint">建议前往模型中心替换为已测通的健康模型，再重新生成。</span>
  </div>
  <div class="err-actions">
    <button type="button" class="sls-cta-attn is-danger">换健康模型重试</button>
    <button type="button" class="quiet-btn">×</button>
  </div>
  <details class="err-details">
    <summary>查看工程细节</summary>
    <pre class="code-block">code=HTTP_401 | source=deterministic_fallback | model=...</pre>
  </details>
</div>
```

- **人话翻译原则**：`401 → 密钥无效或已过期`、`429 → 请求太频繁，已限流等待`、`timeout → 响应超时`、`deterministic_fallback → 已临时退回规则方案`、`NO_VERDICT → 本次未取得有效评审结论（非质量不合格）`。
- **常驻原则**：`.toast.err` 与 `.toast.warn` **禁止自动 `setTimeout` 移除**，必须带可见 `×` 关闭按钮。

---

## 五、禁止事项（Anti-Patterns）

以下做法在代码评审与 AI 协作中一律视为违规范，直接打回：

1. **禁止硬编码角色数量或角色名**：不得在 HTML/JS/文案中写死「10 个角色」「11 个 Agent」「共 28 个岗位」或固定角色清单；一律由后端 `ALL_LAYER_ROUTING_ROLES` / `station_board` 动态读取并区分「任务组」与「Agent 角色」。
2. **禁止把 L2 过期 `RUNNING` 标成绿灯**：后端状态机残留 `RUNNING` 但 `active_job_id == null` 且 0 派发 / L3 未真实生产时，严禁渲染绿色呼吸灯；必须按真实阻断/待办态显示（`待选技术栈` / `待批准验收标准` / `就绪待开工`）。
3. **禁止隐藏人工关口**：严禁把 G1 / G2 / G4、模型降级或待审实物只藏在右侧栏 tab、折叠菜单或需要滚屏寻宝的角落；必须置顶行动条或弹 `#studio-attention-modal`。
4. **禁止向用户裸抛原始 JSON / 代码栈 / 内部错误码**：主文案禁止直接拼出 `JSON.stringify(...)`、Python traceback、`ERR_*` 或 64 位 SHA 字符串；所有技术排查信息一律收进默认收起的 `<details>`。
5. **禁止在 Studio 外壳内重复渲染顶栏 / KPI 噪音**：`body.in-studio` 下子页面不得再展示第二套项目导航栏、重复 KPI 四宫格或无意义的空岗位占位条。
6. **禁止自动销毁错误/降级提示**：禁止让失败 toast、401/429 告警或建图降级提示在 3–5 秒后悄然消失。
7. **禁止脱离 Token 手写色值或新建平行主题文件**：不得新建 `theme-v2.css` / `dark-mode.css` 等平行主题；不得在规则里写死已有 Token 对应的 hex（如 `#17191d`、`#d4b475`、`#e5ca93`、`#6cb88c`、`#c45a45`、`#f2efe8`）。
8. **禁止使用低对比度极小字号与刺眼高饱和色**：正文中禁止使用 `< 10.5px` 字号（尤其是 `8.5px / 9px`）；禁止引入纯霓虹绿/纯亮红/Tailwind 亮蓝紫破坏「沉静牌桌」哑光质感。

---

## 六、现有样式漂移审查清单（供一次性对齐）

以下为只读静态扫描实证（扫描时间基准：当前工作区 `deliberation_frontend/styles.css`、`studio_frontend/theme.css`、`studio_frontend/styles.css`、`frontend/styles.css`，附注 `frontend/architecture.css`）。

### 6.1 跨层 `:root` Token 漂移对比表

| Token | L1 基准 (`deliberation_frontend/styles.css`) | Studio (`studio_frontend/theme.css`) | L2/L3 (`frontend/styles.css`) | 建议统一值 |
| :--- | :--- | :--- | :--- | :--- |
| `--border-strong` | `rgba(255,255,255,0.17)` | `rgba(255,255,255,0.165)` | `rgba(255,255,255,0.16)` | `rgba(255, 255, 255, 0.165)` |
| `--gold-border` | `rgba(212,180,117,0.68)` | `rgba(212,180,117,0.62)` | `rgba(212,180,117,0.68)` | `rgba(212, 180, 117, 0.68)` |
| `--gold-bright` | 缺失 | `#e5ca93` | `#e5ca93` | 补齐 `#e5ca93` |
| `--gold-frame` | `rgba(212,180,117,0.20)` | 缺失 | `rgba(212,180,117,0.20)` | 补齐 `rgba(212, 180, 117, 0.20)` |
| `--text-dim` | 缺失 | `#b4b2aa` | `#b4b2aa` | 补齐 `#b4b2aa` |
| `--text-muted` | `#a19f97` | `#98968e` | `#a19f97` | **`#a19f97`** |
| `--text-faint` | `#78766f` | `#75736c` | `#78766f` | **`#78766f`** |
| `--ok-soft` | `rgba(108,184,140,0.12)` | `rgba(108,184,140,0.13)` | `rgba(108,184,140,0.13)` | `rgba(108, 184, 140, 0.13)` |
| `--warn-soft` | `rgba(207,160,88,0.12)` | `rgba(207,160,88,0.13)` | `rgba(207,160,88,0.13)` | `rgba(207, 160, 88, 0.13)` |
| `--danger-soft` | `rgba(196,90,69,0.14)` | `rgba(196,90,69,0.15)` | `rgba(196,90,69,0.15)` | `rgba(196, 90, 69, 0.15)` |
| `--steel` / `--steel-soft` | 缺失 | `#7ba1b7` / `0.14` | `#7ba1b7` / `0.14` | 统一补齐 |
| `--radius-card` | `16px` | `15px` | `16px` | **`16px`** |
| `--radius-panel` | 缺失 | `13px` | `14px` | **`14px`** |
| `--radius-btn` | `10px` | `9px` | `10px` | **`10px`** |
| `--bg-bar` | 缺失 | `#101114` | 缺失 | 移入共用底座 |
| `--ease-out` | 缺失 | 在 `styles.css:L8` 定义 | 在 `:root:L55` 定义 | 移入共用底座 |

> **附注：`frontend/architecture.css`**（独立画布样式）有 31 个 `:root` 变量均与主干轻微偏移（如 `--bg-center: #17191e`、`--surface: #171a20`、`--surface-elevated: #252933`、`--surface-top: #1f222a`、`--danger: #cf624d`、`--warn: #d4a45a`、`--steel: #7ba6c2`、`--celadon: #64ada2`、`--plum: #b792c2`、`--text-muted: #98968e`），对齐时建议直接复用 `theme.css` 或同步回第二节标准值。

### 6.2 `studio_frontend/styles.css` 具体漂移点（1,312 行，共 23 处硬编码 hex）

| 行号 / 选择器 | 当前问题值 | 建议统一值 |
| :--- | :--- | :--- |
| `L48` `.studio-bar` | `#16181c` | `var(--surface-top)` 或 `rgba(22, 24, 28, 0.96)`（或新增 `--bg-bar-top`） |
| `L192` `.bridge-connector.ready`、`L259` `.studio-btn.primary`、`L1164` `.sls-cta-attn` | `#151411`、`#161410`（两套近似黑金字色） | `var(--gold-ink)`（`#151412`） |
| `L276` `.studio-btn.danger-outline`、`L607` `.chip.bad`、`L887` `.err-banner`、`L1135` `.sls-state-pill.blocked` | `#e49786`、`#f0b3a6`（×2）、`#ffb4a4`（4 种浅红） | `var(--danger-text)`（`#f0a695`） |
| `L877` `.warn-banner`、`L980` `.studio-toast.warn` | `#e6c68c`、`#f2d59b` | `var(--warn-text)`（`#f0c97e`） |
| `L787` `.chip.cli` | `#8cc4d8` | `var(--steel-text)`（`#a7cce2`） |
| `L1125` `.sls-state-pill.working` | `#9be0b8` | `var(--ok-text)`（`#96ddb3`） |
| `L1177–L1179` `.sls-cta-attn.is-danger` | 硬编码 `#f08a75`、`#e0725c`、`#c45a45`、`#fff` | `border-color: var(--danger-text); background: linear-gradient(180deg, #d86b55 0%, var(--danger) 100%); color: #ffffff;` |
| `L965` `.studio-toast`、`L1201` `.studio-attn-card` | `#1d2026`、`#1d2027`、`#14161b` | `var(--surface-top)` / `var(--surface)` |
| `L1274` `.studio-attn-media-card`、`L1284` img、`L1299` `.studio-attn-input` | `#0b0c10`、`#07080b`、`#171a21` | `var(--surface-well)` / `var(--bg-edge)` / `var(--surface)` |
| `L1200` `.studio-attn-card` / `L308` `.links-popover` / `L903` `.plugin-card` | 硬编码 `border-radius: 16px / 14px / 13px` | 统一引用 `var(--radius-card)` / `var(--radius-panel)` |
| `L24` `html, body` | `font-size: 13px`（L1/L2 为 `13.5px`） | 建议统一为 `13.5px` 或按外壳紧凑度显式备注 |
| `L1049` `.studio-mode-pill` | `font-size: 10.5px !important` | 移除 `!important` 覆盖 |

### 6.3 `frontend/styles.css` 具体漂移点（5,031 行，共 198 处硬编码 hex / 107 种唯一值）

| 优先级 | 行号 / 选择器 | 当前问题值 | 建议统一值 |
| :--- | :--- | :--- | :--- |
| **P0 语义冲突** | `L4420`、`L4563`、`L4627`、`L4676`、`L4726`、`L4750`、`L4839`（`.wf-*` 四态桶 `.bk-running`） | **用金色 `--gold-bright` 表示「运行中」**，与 `#studio-live-strip.is-working`（绿色）直接冲突；且缺失第 5 态 **`.bk-attention`（待审核/待决定）** | `.bk-running` 改为 **`var(--ok)` + 呼吸绿点动画**；新增 **`.bk-attention`** 使用 `var(--gold-bright)` + `seAttentionGlow` |
| **P0 缺失动效** | `L4726` `.wf-bk-dot.bk-running`、`L4973` `.l2-pulse-dot` | 静态圆点，无呼吸动画 `@keyframes` | 接入 `sePulseDot 1.5s infinite` |
| **P1 重复硬编码 Token** | `L206`/`L263`/`L801`/`L992`/`L1338`/`L1395`/`L1511`/`L2515`（`#17191d` ×9） | 硬编码 `#17191d` | `var(--surface)` |
| **P1 重复硬编码 Token** | `L3208`/`L3406`/`L4504`/`L4894`（`#e5ca93` ×4）、`L4497`/`L4890`（`#d4b475` ×2）、`L4501`/`L4893`（`#6cb88c` ×2）、`L4503`（`#cfa058`）、`L4496`/`L4889`（`#7ba1b7` ×2）、`L4500`/`L4892`（`#c292d6` ×2） | DAG 连线与图例直接写死 hex | 分别替换为 `var(--gold-bright)`、`var(--gold)`、`var(--ok)`、`var(--warn)`、`var(--steel)`、`var(--plum)` |
| **P1 浅色文字碎片化** | 绿字 `#96ddb3` (×4) / `#a5e0bd` (×4) / `#96d6b0` (×4) / `#93dbb1` (×4)；红字 `#f0a695` (×7) / `#f4aea0` (×4) / `#e59383` (×3) / `#e88f7c` (×3) / `#f4b2a4` (×2)；金/琥珀 `#e8c98f` (×8) / `#f0d7a4` (×5) / `#f0ca89` (×3) / `#f0c56a`；青字 `#a9ded6` (×11) / `#9ed0c9` (×6)；蓝字 `#a7cce2` (×3) / `#a9cada` (×2) | 同义浅色多达 20+ 种，分布在 `L891–L896`、`L3119–L3409`、`L3830–L3840`、`L4419–L4840` | 收编到 `var(--ok-text)` / `var(--danger-text)` / `var(--warn-text)` / `var(--celadon-text)` / `var(--steel-text)` / `var(--plum-text)` |
| **P1 高饱和偏色** | `L3126` `#f0c56a`、`L3159` `#d9a25f`、`L3198` `#d06a55`、`L3246` `#a8793d`/`#d9ac64`、`L3701` `#b88648`/`#e0ad63`、`L514`/`L1185` `#b89452` | 偏离低饱和哑光色系 | 收编到 `var(--gold)`、`var(--warn)`、`var(--danger)` 渐变 |
| **P2 极小字号** | `L3739`/`L3756`（`8.5px` ×2）、多处 `9px`（×22）、`9.5px`（×40）、`9.8px`（×2） | 低于可读下限 `10.5px` | 正文与标签提升至 `>= 10.5px`，仅角标底线 `10px` |
| **P2 `border-radius` 离散** | 15 种非变量值（`2/3/4/5/6/7/8/9/10/11/12/13/18px` + `50%` + `999px`） | 圆角阶梯过碎 | 统一收口到 6 档 Token（`16/14/12/10/8/999px`） |
| **P2 `z-index` 碰撞** | `L1386`（`800`）/`L1444`（`900`） | 与 Studio `#studio-attention-modal`（`900`）同层（目前靠 iframe 隔离，未来合页会撞） | L2 内部弹窗统一 `<= 800`，顶部加载条保持 `9999` |

### 6.4 `deliberation_frontend/styles.css` 具体漂移点（3,406 行，共 55 处硬编码 hex）

| 行号 / 选择器 | 当前问题值 | 建议统一值 |
| :--- | :--- | :--- |
| `L358`、`L579`、`L1163`、`L1432`、`L1777` | 硬编码 `#17191d`（×5） | `var(--surface)` |
| `L1381` `.tree-play-card h4`、`L1838` `.req-card-head h4` | 硬编码 `#f2efe8`（×2） | `var(--text)` |
| `L421` `.stage-bar h2`、`L436` `.cue-block h2`、`L1671`、`L1757` | `#f5f2eb`、`#f5f2ea` | `var(--text)` |
| `L1335` `.duel-vs` | `font-family: Georgia, serif;`（全站唯一离群衬线体） | 若属意装饰性“VS”徽记请注释保留，否则改 `var(--font-sans)` / `var(--font-mono)` |
| `L1107`/`L1144` `#9ad2b0`、`L1194`/`L1995` `#8bc8a5` | 两种浅绿 | `var(--ok-text)`（`#96ddb3`） |
| `L2779`/`L2901`/`L3172`/`L3224`/`L3291` `#eb9d8f`（×5）、`L1145` `#e29686`、`L2633` `#e07a6a` | 三种浅红 | `var(--danger-text)`（`#f0a695`） |
| `L1056` `#dcc28d`、`L1195` `#deb673`、`L2906` `#e6cb93` | 三种浅金/琥珀 | `var(--gold-bright)` / `var(--warn-text)` |
| `L2911`/`L3163` `#95d6ce` | 浅青（与 `--celadon-text` 接近） | `var(--celadon-text)`（`#a9ded6`） |
| `L184`/`L818` `.project-menu`、`.extra-pillar-menu` | `#1f222a → #15171c` | `var(--surface-top) → var(--surface)` |
| `L1459` `.toast.err` | 硬编码 `#2c1d1b` | `var(--danger-soft)` 叠 `var(--surface)`（如 `color-mix` 或 `rgba(196, 90, 69, 0.2)`） |
| `L1432` `.modal`、`L1484–L1490` 顶部条、`L1446`/`L2377` `.toast-root` | `.modal` 圆角 `18px`、`z-index: 50`；`.toast-root` 双重定义（`bottom: 22px` 被 `L2377` 覆盖为 `72px`） | 圆角改 `var(--radius-card)`（`16px`）；合并重复 `.toast-root` |
| **保留例外** `L2447` `.db-canvas` | `background: #f7f3e8;` | **有意保留**：模拟纸面实体白板设计图画布，不属于暗色 UI 漂移，建议补 `/* 纸面画布例外 */` 注释 |

---

## 七、对齐与验收清单（提交前端 PR 前必勾）

- [ ] 新增/修改样式仅引用 `theme.css` / 本规范第二节定义的 `:root` 变量，无新增裸 hex。
- [ ] 状态展示严格遵守五态语义（**工作中 = 绿呼吸**、**待你决定/待审 = 金高亮**、**完成 = 绿稳态**、**排队 = 灰蓝**、**异常/阻塞 = 朱红常驻**），无过期假绿灯。
- [ ] 未硬编码角色数量或名称，L3 区分「任务组」与动态 Agent 槽位。
- [ ] 所有人工关口均前置到 `#l2-action-bar` 或 `#studio-attention-modal`，无隐藏 tab 寻宝。
- [ ] 错误与降级提示常驻可关，无 3 秒自动消失；原始 JSON / 堆栈 / SHA 均已收进 `<details>`。
- [ ] 在 Studio 外壳内（`body.in-studio`）无重复顶栏与重复 KPI 卡片。
- [ ] 通过 L0 前端断言（`node --check`、`tests/ui_truth_frontend.test.mjs`、`tests/test_arch_viz_frontend.mjs`）。

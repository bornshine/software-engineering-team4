# HTML5 标杆成品：《红章断桥》（`siege-escort-5min` / `v1.0.0`，L1 真 API 冻结 + 协作直出）

## 发布元数据

| 字段 | 值 |
|---|---|
| **项目名 / ID / 版本** | 《红章断桥 · 器械截获与运输护送》 / `siege-escort-5min` / `v1.0.0`（实机迭代至 v8） |
| **目标引擎** | `html5-web`（零外部依赖离线 Canvas + WebAudio，含单文件试玩版与模块化源码） |
| **系统基线 Commit** | `new-SE@e613c1be37d3f3699361e3e794ca2b85ddf0de19`（2026-12-24 归档） |
| **L1 冻结交接包** | `layer1-handoff/v1.2`（`siege-escort-5min@v1.0.0`，`canonical_sha256: cf8af1ad1674bd579f25a26e09cd0c7e4cd16911d2427ebe24ce0c046c4f7f9c`，8/8 拦截器全过，`2026-12-20T08:09:14Z` 导演签批） |
| **产出路径与状态** | **L1 真实 API 冻结需求 + 人工/AI 协作直出落地标杆版**（**非** L2→L3 `TotalMerger` 全自动 `RELEASED`） |
| **参与模型与协作方** | L1 讨论层真实 API：`DeepSeek V4.1 Flash`、`MiMo V2.6 Flash`、`Qwen 3.8 Flash`、`Qwen 3.8 Max`；HTML5 原型实现与 8 轮实机重构：`Napori232` 主导设计/实玩验收 + `Google Antigravity (Gemini)` 协作编码与自动化回归 |
| **实机入口与回归验证** | 真实无头 Edge（CDP）多轮端到端验证通过（0 console errors、0 uncaught exceptions）：验证火把/暗夜潜行（朝向视野锥 + `1.65s` 隐匿 + `146px` 影袭）、Thronefall 式三军阵（护车/圆阵挡箭/长蛇齐冲 + `F` 插旗/`G` 召回）、第一幕 5 拍引导、第三幕背景巨监「铁砧·霍恩」控车三件套（焦油滩/空投铁桩/巨拳震退）与「急行冲门 / 破拳返桶碎 3 印轰渊」双路线通关 |
| **设计草图与自测记录** | `docs/一页设计草图与自测记录.md` |

## 本机一键打开试玩

### 方式一：单文件零依赖直接双击（推荐）
直接用 Chrome / Edge / Firefox 双击打开：

```text
release/html5/2026-12-24_siege-escort-5min_v1.0.0_l1-manual/game/红章断桥_器械截获与运输护送_试玩版.html
```

### 方式二：源码目录运行或重新打包单文件

```powershell
# 直接打开模块化源码入口（或用任意静态服务器预览）
Start-Process release\html5\2026-12-24_siege-escort-5min_v1.0.0_l1-manual\game\index.html

# 若修改 js/ 或 styles.css，可运行打包脚本重新生成单文件 HTML
cd release\html5\2026-12-24_siege-escort-5min_v1.0.0_l1-manual\game
python build_single_html.py
```

## 目录内容

```text
2026-12-24_siege-escort-5min_v1.0.0_l1-manual/
├── RELEASE_INFO.md                               # 本发布说明与诚实证据边界
├── docs/
│   └── 一页设计草图与自测记录.md                   # v1→v8 实机自测诊断、改动与 AI 标注
└── game/
    ├── 红章断桥_器械截获与运输护送_试玩版.html     # 零依赖离线单文件试玩版
    ├── index.html                                # 模块化源码入口
    ├── styles.css                                # 版画风暗墨朱章 UI 与卷轴样式
    ├── build_single_html.py                      # 单文件内联构建脚本
    └── js/
        ├── spec.js                               # 常量、三幕剧情对白与图鉴配置
        ├── audio.js                              # 程序化 WebAudio 音效/打击/环境音
        ├── engine.js                             # 核心玩法、视野锥、三军阵与巨监 Boss 状态机
        ├── renderer.js                           # Canvas 木刻版画渲染与视觉反馈
        └── main.js                               # 输入映射、极简 HUD、战法卷轴与结算海报
```

## 诚实边界说明
- **明确区分口径**：本成品**不是**经由 L2 编排层（`orchestrator/`）→ L3 执行层（`execution_plane/total_merger.py`）全自动派单合流并由 `QA-FINAL` 签发 `RELEASED` 的自动化管线产物，**不得用于宣称 L2→L3 全自动管线的表现或完成度**；
- **真实证据范围**：
  1. L1 讨论层由本仓库真实多智能体讨论系统调用真实付费 API 跑完并冻结 `layer1-handoff/v1.2`（`canonical_sha256` 见上表，8 项拦截器全绿）；
  2. 游戏实现（`game/`）是在冻结 L1 需求基础上，由项目成员 `Napori232` 主导 8 轮实机试玩诊断与玩法/UI/Boss 重构、配合 `Google Antigravity (Gemini)` 协作直出落地的完整 4–5 分钟可玩 HTML5 标杆成品；
  3. 仅归档轻量化源码、离线单文件试玩版与 Markdown 设计自测记录，不包含个人实名归档压缩包与大体积录屏二进制文件。

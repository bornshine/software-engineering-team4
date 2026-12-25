# Release 成品归档库（`release/`）

> 本目录**专门存放经真实 API 全链路跑通并达成 `RELEASED` 的游戏成品与交付证据**。  
> **硬规定**：仅允许归档真实 API + 真实引擎入口硬门验收通过的成品，**严禁将 Mock/桩产物放进本目录**。

## 目录规范

```text
release/
├── README.md                                          # 本台账与归档规范
├── html5/
│   └── <YYYY-MM-DD>_<project_id>_<version>_<sha>/     # HTML5 真实 API 成品
│       ├── RELEASE_INFO.md                            # 必填：基线 commit、用量、真实入口证据、试玩命令
│       └── game/                                      # 完整可运行游戏工程
└── godot/
    └── <YYYY-MM-DD>_<project_id>_<version>_<sha>/     # Godot 真实 API 成品/导出包/录屏
        ├── RELEASE_INFO.md
        └── ...
```

## 已归档 RELEASED 版本总台账

| 引擎 | 目录 | 对应基线 | 状态 | 验收证据与试玩方式 |
|---|---|---|---|---|
| **HTML5** | `html5/2026-12-21_xiyou-nverguo_v1.0.0_8814cdf/` | `new-SE@8814cdf` | **✅ 已归档完整 61 文件** | 62 次真实调用 / $1.13，真实 Edge 浏览器点击 `playing→won`；进入 `game/` 执行 `node tools/serve.mjs` 即可浏览器打开 |
| **Godot 4** | `godot/2026-12-22_one-click-door-godot_v1.0.0_665a5a5/` | `new-SE@665a5a5` | **✅ 已归档成品包 zip（`one-click-door-godot-v1.0.0-RELEASED.zip`，93.9KB，含完整 `game/` 工程与 wav 音频）** | 6/6 组真跑合流、Godot 4.7.2 无头导入+主场景终局断言通过、`release/v1.0.0`（当时 O6 接缝未开启） |
| **Godot 4（`v3 + XINTEG-STATIC-01`）** | `godot/2026-12-25_one-click-door-godot_v1.0.0_1ff7725/` | `new-SE@1ff7725` | **✅ 已归档完整 125 文件（1,874.3 KB，含 4 套 SVG 美术 / 3 套 WAV 音频 / 叙事 / 3 份 SYS / 集成测试）** | 9/9 组全真 API 合流（`--model-claims` 跨厂商动态模型池，158 次调用 / `$12.03`）、**`XINTEG-STATIC-01` 3 项接缝检查全 `REAL PASS`**、`QA-FINAL` (`glm-5.4`) + 本机 Godot 4.7.2 真实入口 `playing→won` 与 `runtime_integration.gd` 全过、`release/v1.0.0`；用 Godot 4.7.2 打开 `game/project.godot` 按 F5 即玩 |

## L1 真实 API 冻结 + 人工/AI 协作落地标杆版（非 L2→L3 全自动 `RELEASED`）

> 以下成品由本系统 **L1 讨论层真实 API** 跑完并冻结 `layer1-handoff`，再由成员主导玩法/实机迭代与 AI 协作直接落地为完整可玩版本。为严格守住诚实证据边界，本栏与上方「L2→L3 全自动 `RELEASED`」分列，**不作为 L2→L3 全自动管线 `RELEASED` 证据**。

| 引擎 | 目录 | 对应基线 | 状态 | 验收证据与试玩方式 |
|---|---|---|---|---|
| **HTML5** | `html5/2026-12-24_siege-escort-5min_v1.0.0_l1-manual/` | `new-SE@e613c1b` + `L1 handoff/v1.2` | **✅ 已归档源码 + 单文件离线版（v8）** | L1 真实 API 冻结（`cf8af1ad…`，8/8 拦截器通过）+ 8 轮实机/Edge CDP 回归 0 报错（火把/暗夜潜行 + 三军阵 + 巨监 Boss 双解法通关）；双击 `game/红章断桥_器械截获与运输护送_试玩版.html` 即玩 |

## 新成品入库清单（验收官 `Napori232` 放行后归档）
1. 按 `<YYYY-MM-DD>_<project_id>_<version>_<short_sha>` 新建子目录；
2. 附上完整 `RELEASE_INFO.md`（写清 commit SHA、隔离仓 tag、调用次数/费用、真实入口证明、对应 `docs/reports/` 报告路径、试玩命令）；
3. 同步更新本文件总台账。

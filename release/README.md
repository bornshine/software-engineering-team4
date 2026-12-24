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
| **Godot 4** | `godot/2026-12-22_one-click-door-godot_v1.0.0_665a5a5/` | `new-SE@665a5a5` | **✅ 已归档成品包 zip（`one-click-door-godot-v1.0.0-RELEASED.zip`，93.9KB，含完整 `game/` 工程与 wav 音频）** | 6/6 组真跑合流、Godot 4.7.2 无头导入+主场景终局断言通过、`release/v1.0.0` |

## 新成品入库清单（验收官 `Napori232` 放行后归档）
1. 按 `<YYYY-MM-DD>_<project_id>_<version>_<short_sha>` 新建子目录；
2. 附上完整 `RELEASE_INFO.md`（写清 commit SHA、隔离仓 tag、调用次数/费用、真实入口证明、对应 `docs/reports/` 报告路径、试玩命令）；
3. 同步更新本文件总台账。

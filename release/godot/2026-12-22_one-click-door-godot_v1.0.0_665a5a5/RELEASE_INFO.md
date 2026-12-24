# Godot 4 真实 API 发布成品：`one-click-door-godot` (`v1.0.0`)

## 发布元数据

| 字段 | 值 |
|---|---|
| **项目 ID / 版本** | `one-click-door-godot` / `v1.0.0` |
| **目标引擎** | `godot4-2d`（Godot 4.7.x 无头验证） |
| **系统基线 Commit** | `new-SE@665a5a54c7e4f0b31830069e9f91292468c75dbc`（2026-12-22） |
| **最终状态** | **全链路 `RELEASED`（`release/v1.0.0`）** |
| **链路覆盖** | L1 讨论冻结 handoff → L2 建图派单 → L3 6/6 必需组合流（batch2 续跑 12/15 波）→ QA-FINAL 真实 Godot 无头入口全过 → `RELEASED` |
| **负责人** | `bornshine`（执行层负责人） |

## 归档待补件
- [x] `bornshine` 已于 2026-12-24 补入成品包 `one-click-door-godot-v1.0.0-RELEASED.zip`（完整 `game/` 工程，含 wav 音频；解压后用 Godot 4.7 打开 `game/project.godot` 试玩，连按气泡涨到阈值松手砸门）。

## 诚实边界说明
- 本批次 `RELEASED` 时接缝检查（O6）尚未强制开启；后续 `52191ad` / `2a20609` 正在推进开启 `XINTEG-STATIC-01` 接缝门后的新批次全链路真跑。

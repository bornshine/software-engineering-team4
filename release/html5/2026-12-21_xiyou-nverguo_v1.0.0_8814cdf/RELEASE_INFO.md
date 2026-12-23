# HTML5 真实 API 发布成品：`xiyou-nverguo` (`v1.0.0`)

## 发布元数据

| 字段 | 值 |
|---|---|
| **项目 ID / 版本** | `xiyou-nverguo` / `v1.0.0` |
| **目标引擎** | `html5-web` |
| **系统基线 Commit** | `new-SE@8814cdf5e4d4b315ef27527579ccd0ecadbee5c2`（2026-12-21） |
| **隔离发布仓 Tag** | `release/v1.0.0` @ `ec8b24309826fc8c9033012fd82e4be59770b14c` |
| **最终状态** | **L3 `RELEASED` + L2 投影 `RELEASED`** |
| **真实模型用量** | L3 账本 **62 calls / $1.128283**（非计费重试 2 次；L2 架构/QA 另计） |
| **真实入口验收** | `entry_result=PASS`、`verification_strength=REAL_BROWSER_POINTER_CLICK_OBSERVED_STATE`（真实 Edge 浏览器点击 `[data-testid="game-start"]`，观测 `[data-testid="game-state"]` `playing → won`） |
| **独立 L2 QA 结论** | `PASS`（`auto/qwen4-max`）；9 个已批准回放场景全过；build/smoke 全过 |
| **完整测试报告** | `docs/reports/12_21_API测试报告_8814cdf.md` |

## 本机一键打开试玩 / 演示

在仓库根目录执行（需安装 Node.js）：

```powershell
cd release\html5\2026-12-21_xiyou-nverguo_v1.0.0_8814cdf\game
node tools/serve.mjs
```

启动后按终端提示地址在 Chrome / Edge 中打开即可直接查看与交互。

## 诚实边界说明
- 本次运行中 L2/L3 6 个必需组全部由真实模型生产、总合流并通过真实浏览器入口硬门与独立 L2 QA；
- 边界：本轮从既有冻结 handoff 续起；`8814cdf` 基线上 A0a-B2 接缝检查处于 fail-open 状态（已在后续 `d426279`/`52191ad` 修复）；中途人工做过 1 次 `operator retryround`、1 次模型切换与 3 次定向 `reject_total` 返工；`main.js` 为单步点击推进最小可玩实现。

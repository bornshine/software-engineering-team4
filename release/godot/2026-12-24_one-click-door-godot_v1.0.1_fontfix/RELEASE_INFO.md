# one-click-door Godot v1.0.1-fontfix（2026-12-24）

基于 v1.0.0 RELEASED 包（`../2026-12-22_one-click-door-godot_v1.0.0_665a5a5/`，
原包未动）重打包，只修 Godot Web 中文豆腐块：

- 新增 `game/assets/fonts/`：Noto Sans CJK SC 子集（SIL OFL 1.1，704 字，
  改名 SE CJK Subset）+ DejaVu Sans 符号子集（↻ 等）+ FontVariation
  `se-cjk-font.tres` + 两份授权文本 + README + `.import`。
- `game/project.godot` 新增 `[gui] theme/custom_font` 指向该 FontVariation。
- `game/src/main.gd` HUD 绘制字体由 `ThemeDB.fallback_font` 改为显式
  preload 内嵌字体（Web 端无系统字体兜底）。

其余文件与 v1.0.0 逐字节相同。zip 为二进制，push-files 推不了，
需浏览器上传 GitHub。

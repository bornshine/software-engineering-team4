# HTML5 Web (Canvas 2D / Vanilla JS) 执行层引擎插件（`html5-web`）

本插件为第三层执行层提供**零构建原生 HTML5** 技术栈：

- 生成 `TechProfile`：`language=javascript`、`render=html5_canvas`、`data_format=json`，使用 Node 执行无头构建校验与场景回放；
- TECH-001 后注入可直接在浏览器打开的工程骨架：`game/index.html`、`game/styles.css`、`game/src/main.js`（Canvas 2D 渲染 + 可扩展入口）；
- 注入工具脚本：`game/tools/scenario_replay.mjs`（权威 `scenario/v1` 回放器）、`build_check.mjs`、`run_smoke_tests.mjs`、`perf_probe.mjs`、`save_load_check.mjs`、`render_preview.mjs`、`serve.mjs`（本地静态服务器）；
- 向执行层 AI 提示注入 HTML5 / ES Modules / Canvas 2D 规范，并对 `.html` / `.js` / `.json` 产物做静态校验。

## 启用与自动选型

在工作台「引擎插件」面板点击「启用并选用」（或 `POST /api/studio/engine-plugins/configure`，`{"action":"set_enabled","plugin_id":"html5-web","enabled":true}`）后，系统会自动将该插件设为当前技术栈；后续未显式指定引擎的项目会直接采用 HTML5 技术栈开始制作。

## 本地试玩

启用后生成的项目可在 `game/` 目录下执行：

```bash
node tools/serve.mjs --port 8080
```

然后访问 `http://127.0.0.1:8080/` 即可直接试玩。

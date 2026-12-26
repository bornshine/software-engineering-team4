# UI 多厂商模型配置对齐与完善清单（交接规格书）

> 基线提交：`origin/new-SE@d004020`（2026-12-26）  
> 背景：后端已于 `f967f99` 完成产品通用性清理（`se_llm/http_client.py` 成为多厂商 HTTP 单一事实源，支持原生 Google Gemini / Anthropic / DeepSeek / OpenAI / Magpie / Ollama / LM Studio / `compatible`，且 `ModelPoolStore` 已改为通用默认发现并全局强拦截 `BANNED_MODELS`）。  
> 本文档列出**前端 UI（以及 1 处可选 L1 后端收口）需要补齐的改动清单**，可直接按项派给组员实施。

---

## 0. 后端权威枚举与默认值（单一事实源，禁止另写）

所有前端下拉选项、默认 `api_base`、`api_key_env` 须与 [se_llm/http_client.py](../se_llm/http_client.py) 保持一致：

| `provider` 规范值 | 默认 `api_base` | 默认 `api_key_env` | 说明 |
|---|---|---|---|
| `magpie` | `http://127.0.0.1:3425/v1` | `MAGPIE_API_KEY` | 本地 Magpie 反代网关 |
| `openai` | `https://api.openai.com/v1` | `OPENAI_API_KEY` | OpenAI 官方 |
| `anthropic` | `https://api.anthropic.com/v1` | `ANTHROPIC_API_KEY` | Anthropic 原生 Messages（兼容别名 `claude`） |
| `google` | `https://generativelanguage.googleapis.com/v1beta` | `GEMINI_API_KEY` | Google Gemini 原生 REST（兼容别名 `gemini`，后端亦回退读 `GOOGLE_API_KEY`） |
| `deepseek` | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` | DeepSeek 官方 |
| `ollama` | `http://127.0.0.1:11434/v1` | `OLLAMA_API_KEY` | 本机 Ollama（loopback 免密可用） |
| `lmstudio` | `http://127.0.0.1:1234/v1` | `OPENAI_API_KEY` | 本机 LM Studio（loopback 免密可用） |
| `compatible` | `""`（用户自填） | `OPENAI_API_KEY` | 任意 OpenAI 兼容自定义中转/网关 |

本地 CLI `provider` / `runtime` 规范值：`["agy-cli", "codex-cli", "claude-cli", "gemini-cli"]`。

---

## 1. 修改任务清单（按优先级）

### 任务 1（P1）· Studio 统一模型中心：补齐 `ollama` / `lmstudio` 与默认环境变量

- **文件**：[studio_frontend/app.js](../studio_frontend/app.js)（改动后同步上调 [studio_frontend/index.html](../studio_frontend/index.html) 中 `app.js?v=...` 版本号，防浏览器缓存）
- **现状问题**：
  1. 第 `1307` 行手动添加/编辑模型下拉 `pOpts` 为：
     ```js
     const pOpts = isCli ? ["agy-cli", "claude-cli", "codex-cli", "gemini-cli"] : ["magpie", "compatible", "openai", "anthropic", "google", "deepseek"];
     ```
     缺少 `ollama`、`lmstudio`（自动扫描能看到，手动新增/编辑选不到）。
  2. 第 `1104-1110` 行 `defaultEnvFor(provider)` 缺少 `ollama → "OLLAMA_API_KEY"` 分支（与后端 `http_client.py:55` 不一致）。
  3. 切换 `provider` 下拉时（第 `1692-1697` 行），未给 `api_base` 自动填入该 provider 的默认占位/默认值（如切到 `ollama` 仍留着旧的 `127.0.0.1:3425/v1`）。
- **改动要求**：
  1. `pOpts`（HTTP 分支）补全为：`["magpie", "openai", "anthropic", "google", "deepseek", "ollama", "lmstudio", "compatible"]`。
  2. `defaultEnvFor(provider)` 增加 `if (provider === "ollama") return "OLLAMA_API_KEY";`。
  3. 新增 `defaultBaseFor(provider)` 映射（按第 0 节表），在 `provider` 变更且用户未自定义保留或原值为另一预设默认值时自动切换 `api_base`；`compatible` 置空并提示用户填写。
  4. 同步检查手动添加的 `model` input placeholder，按 provider 给友好示例（如 `gemini-2.5-pro`、`claude-sonnet-4-5`、`qwen2.5:14b`）。
- **验收标准**：在 Studio「模型中心」点 `+ 手动添加模型`，能直接选择并编辑 `ollama` / `lmstudio` / `google` / `anthropic` / `compatible`，切换 provider 后 `api_key_env` 与 `api_base` 自动联动且不残留旧 Magpie 地址；点「测通」参数体字段正确。

---

### 任务 2（P1）· L1 策划构思独立模型池页：修正 `"custom"` 并在筛选上对齐 Studio

- **文件**：[deliberation_frontend/app.js](../deliberation_frontend/app.js)
- **现状问题**：
  1. 第 `5184` 行下拉选项写死为：
     ```js
     adapter === "cli" ? ["agy-cli", "gemini-cli", "claude-cli", "codex-cli"] : ["magpie", "google", "openai", "anthropic", "deepseek", "custom"];
     ```
     缺少 `compatible`、`ollama`、`lmstudio`，且 `"custom"` 不是后端规范 provider 名（后端规范是 `"compatible"`）。
  2. 第 `5137-5143` 行 `defaultModelEnv(provider)` 缺少 `ollama → "OLLAMA_API_KEY"`。
  3. 第 `5454` 行调用 `POST /api/settings/model-pool/refresh`（后端 [deliberation/server.py:296](../deliberation/server.py#L296) 已支持接收筛选参数），但页面缺少 Studio 已有的 3 个扫描开关与自定义网关地址输入框。
- **改动要求**：
  1. `providersFor("api")` 改为 `["magpie", "openai", "anthropic", "google", "deepseek", "ollama", "lmstudio", "compatible"]`；对历史配置中已保存的 `"custom"` 读出时映射展示为 `"compatible"`。
  2. `defaultModelEnv(provider)` 增加 `if (provider === "ollama") return "OLLAMA_API_KEY";`；切换 `provider` 时同步更新默认 `api_base`（参考第 0 节表）。
  3. （与 Studio 对齐）在 L1 模型池页补齐 3 个复选框：`allow_cli`（包含本地 CLI）、`allow_non_magpie`（包含 Ollama / LM Studio / 自定义网关）、`exclude_expensive`（排除高价模型，默认不勾选），以及可选 `custom_endpoints` 输入框，点击刷新时一并提交到 `POST /api/settings/model-pool/refresh`。
- **验收标准**：单独启动 `python deliberation_app.py --port 8765` 打开模型池页，能够选择 `compatible` / `ollama` / `lmstudio` / `google` / `anthropic`，也能控制 3 个扫描开关与自定义网关并保存生效。

---

### 任务 3（P2）· L2 编排层独立 `模型配置` 弹窗：升级 Provider 下拉与常用高级字段

- **文件**：[frontend/app.js](../frontend/app.js)（约第 `3962-4035` 行 `openL2ModelsModal`；改动后同步检查 [frontend/index.html](../frontend/index.html) 资源版本号）
- **现状问题**：
  1. `m-qa-provider` 与 `m-ar-provider` 目前是纯文本 `<input>`，且 `m-qa-keyenv` / `m-ar-keyenv` 空值兜底写死 `"MAGPIE_API_KEY"`。
  2. 切换 `mode`（`api` / `cli`）或 `provider` 时没有自动联动默认 `api_base`、`api_key_env`。
  3. 弹窗未暴露可选的 `api_key`（留空则走环境变量）、`reasoning_effort`、`stream`（QA 常用）字段。
- **改动要求**：
  1. 将 `m-qa-provider`、`m-ar-provider` 改为 `<select>`（`mode === "cli"` 时为 4 个 CLI 选项；`mode === "api"` 时为第 0 节的 8 个 HTTP 选项）；若后端返回非列表中的自定义字符串，保留该选项以免静默覆盖。
  2. 切换 `mode` 或 `provider` 时自动更新 `api_base`（含提示 placeholder）与 `api_key_env` 默认值（按第 0 节表，不再硬编码 `"MAGPIE_API_KEY"`）。
  3. 补齐以下可选输入框（后端 `QaModelRegistry` / `ArchitectModelRegistry` 已支持，注意提交空密码不得覆盖已保存密钥）：
     - `api_key`（`type="password"`，placeholder：`留空则读取环境变量`，展示后端返回的 `has_api_key` 状态徽标）；
     - `reasoning_effort`（`<select>`：默认 / `none` / `low` / `medium` / `high`）；
     - `stream`（checkbox，仅 `ROLE_QA_INTEG` 的 `api` 模式启用）。
  4. **注意**：在 Studio 内嵌 iframe 模式下 `#btn-l2-models` 保持隐藏（统一走 Studio「模型中心」），仅独立访问 `http://127.0.0.1:8000` 时展示。
- **验收标准**：独立打开 L2 页面点「模型配置」，可在 `api`/`cli`、8 个 HTTP provider、4 个 CLI runtime 之间流畅切换并测通；切换 provider 后 `api_key_env` / `api_base` 同步更新。

---

### 任务 4（P2）· L3 执行层 11 角色阵容弹窗：Provider 下拉化与 `fallback_model` 补齐

- **文件**：[frontend/execution.js](../frontend/execution.js)（约第 `1665-1760` 行；涉及 11 角色阵容编辑表单）
- **现状问题**：
  1. 第 `1681` 行 `data-l3r-f="provider"` 是纯文本 `<input>`，用户不容易知道后端支持的规范 provider 名。
  2. 切换 `adapter`（`api` / `cli` / `mock`）或 `provider` 时不联动 `api_base` / `api_key_env`。
  3. 目前仅 `path === "total_qa"` 露出了 `fallback_model` 输入框，4 个 `producer:*` 槽位虽然后端支持 `fallback_model` 却无法在 UI 中配置。
- **改动要求**：
  1. 将 `provider` 改为 `<select>`（或带 `<datalist>` 的组合框以兼容历史值），选项按 `adapter` 动态切换（`api` → 第 0 节 8 项；`cli` → 4 个 CLI；`mock` → `["mock"]`）。
  2. `adapter` 或 `provider` 变更时自动填入对应默认 `api_base` 与 `api_key_env`（`mock` 时禁用/隐藏无关字段）。
  3. 对 `producer:*` 与 `total_qa` 统一露出 `fallback_model` 可选输入框；有 `reasoning_effort` 的角色可选加精简下拉（保持一行紧凑布局，避免撑爆弹窗）。
- **验收标准**：在 L3 执行层 UI 打开 11 角色阵容编辑，切换 `producer:system` 到 `google` / `anthropic` / `ollama` / `agy-cli` 后表单联动正确，保存与「测通」均不破坏未改字段。

---

### 任务 5（可选配套，P2，仅 1 个后端文件）· L1 `api_adapter.py` 收口到共享 `se_llm/http_client.py`

- **文件**：[deliberation/adapters/api_adapter.py](../deliberation/adapters/api_adapter.py)
- **现状问题**：第 `232-276` 行仍自建 Google Gemini / Anthropic 请求体（其中 `if self.provider == "anthropic" and not self.raw_api_base:` 导致用户填入自定义 Anthropic `api_base` 时不会走原生 `/v1/messages`）。
- **改动要求**：复用 `se_llm.http_client` 的 `normalize_http_provider`、`default_api_base_for_provider`、`build_messages_http_request`、`extract_llm_content` / `normalize_llm_response_to_choices`，删除重复的请求构造分支；同步把 L1 `ollama`/`lmstudio` 纳入。
- **验收标准**：补充单测覆盖自定义 Anthropic `api_base`（含 `/v1` 与不带 `/v1`），确认走原生 `/messages` 且 `test_deliberation_v2` / `test_deliberation_stream` / `test_deliberation_resilience` 全绿。

---

## 2. 禁止改动与协作规矩（来自 `AGENTS.md`）

1. **严禁修改**：任何门禁/验收判卷逻辑、`se_contracts/model_pool.py` 的 `BANNED_MODELS`、`execution_plane/total_merger.py`、`orchestrator/engine.py`（除非单独评审）。
2. **禁止硬编码密钥**或把已废弃/禁用模型（`qwen3.7-plus`、`deepseek-v4-pro`）写进默认下拉或示例。
3. **禁止新增平行 API 路由**（所有 UI 改动均基于现有后端路由，见各层 `server.py`）；不得恢复已删除的 `migrateBasisV2ToV3`、`/ccrs`、`/migrate-v3`、`/revoke`。
4. **保持 Godot 插件说明如实展示**：`studio_frontend/app.js` 引擎插件面板必须继续明确提示「Godot AI MCP 插件需用户自行安装，平台不代装、不伪造连接」。
5. **不要遗漏缓存版本号**：修改 `studio_frontend/app.js` / `frontend/app.js` / `frontend/execution.js` 后，如对应 `index.html` 带 `?v=...`，请同步递增小版本号。

---

## 3. 提交前自检与验收命令

```powershell
# 1. 全部 6 份前端 JS 语法检查
node --check studio_frontend/app.js
node --check deliberation_frontend/app.js
node --check frontend/app.js
node --check frontend/execution.js
node --check frontend/architecture.js
node --check frontend/screen.js

# 2. 现有前端契约与拓扑断言
node tests/ui_truth_frontend.test.mjs
node tests/test_arch_viz_frontend.mjs

# 3. 相关 Python 单测（若改了任务 5 再加 deliberation 测试）
.\.venv\Scripts\python.exe -m unittest tests.test_product_universality tests.test_model_pool tests.test_ui_bridge_and_projections tests.test_architecture_ui_and_model_roles -v
# 若动了 deliberation/adapters/api_adapter.py，再加：
# .\.venv\Scripts\python.exe -m unittest tests.test_deliberation_v2 tests.test_deliberation_stream tests.test_deliberation_resilience -v
```

### 人工浏览器点检清单（改完后建议实际点一遍）
1. 启动 `python run_all.py --mock --demo-seed --studio-port 8080 --execution-port 8081`；
2. 打开 `http://127.0.0.1:8080/` → 点右上角「模型中心」→ 点 `+ 手动添加模型` → 依次切换 `google` / `anthropic` / `ollama` / `lmstudio` / `compatible` / `cli`，确认 `api_base` 与 `api_key_env` 联动、排版不溢出；
3. 单独打开 L1（`deliberation_app.py --mock --port 8765`）→ 「模型设置」→ 验证 `compatible` / `ollama` / `lmstudio`、3 个扫描开关、自定义网关输入；
4. 单独打开 L2（`app.py --mock --port 8000`）→ 「模型配置」弹窗 → 验证 QA / DAG 架构师下拉切换、`has_api_key` 状态、`reasoning_effort` 与保存后重开回显；
5. 打开 L3 执行层阵容编辑弹窗 → 验证 11 角色 provider 下拉、`producer:*` `fallback_model`、保存与刷新回显；
6. 浏览器 DevTools Console 确认 **0 报错 / 0 404**。

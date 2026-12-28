# 2026-12-28 实测问题与优化总清单（`proj-040363` / `proj-6c32cc` / `proj-df2bf6`）

> 记录本轮真实 API 试玩（Studio `http://127.0.0.1:8080/`）中发现的所有已实证问题与需求，防止上下文压缩或多人交接遗漏。解决一项勾选一项，随提交更新。

---

## 一、已完成并上线

- [x] **Studio 模型中心布局与点击逻辑重构**（`studio_frontend/app.js` / `styles.css` / `index.html`）
  - 策略与 28 岗位分配提至首屏；单模型横条仅在 `single_model` 策略显示；候选模型池支持搜索、标签页（已入池/全部/CLI/手动）、固定高度滚动与批量勾选；去掉假禁用灰态；顶部吸顶 + 待保存高亮条。
- [x] **模型池批量连通性实测 + 自动跳过失败模型**（`model_library.py` / `deliberation/engine.py` / `deliberation/adapters/base.py` / `studio/server.py` / `studio_frontend/`）
  - 新增 `POST /api/studio/model-pool/probe`，按 API（25s / `max_attempts=1`）/ CLI（45~55s）分别探测并持久化 `probe_status / probe_latency_sec / probe_error / probed_at`；自动路由优先跳过实测失败模型；UI 展示 `✓ 实测 Xs` / `✗ 实测失败` / `未测` 标签并提供「⚡ 测通当前列表」「停用失败模型」按钮。
- [x] **`run_all.py` 自动匹配 L3 `execution.sqlite3` 传输绑定**（`run_all.py`）
  - `--transport` 默认改为 `auto`，启动前只读探测 `execution_remote_binding`（匹配 `http-bridge/v1` → `http`，`exec-protocol/v2` → `spool`），显式冲突时直接清晰报错退出，不再静默触发 L3 全项目 HTTP 500。
- [x] **Step 0 / Step 1 对标参考游戏提取基础支持**（`deliberation/step0_boundary.py` / `deliberation/step1_ideation.py`）
  - Step 0 提取「类似 XX / 具有 XX 观感 / 像 XX 一样 / 《XX》风格 / 参考 XX」为 `key="对标参考游戏"` 锚点，过滤“具体含义/是什么”错误开放槽，并将 `explicit_anchors` / `reference_games` 传入 Step 1。
- [x] **根修 L2↔L3 `409 ERR_EXEC_CONFLICT`（`QA-FINAL` 含 `INTEG-RUNTIME` 边被拒）**（`se_contracts/release_plan.py`）
  - 根因：L2 发布计划在 `QA-FINAL.depends_on` 里加入了 `INTEG-RUNTIME`，而 L3 从 handoff 重建的基线图没有该边，`_task_graph_compatible()` 原先只放行 `extra_keys`（`XINTEG-*`），导致 `TG-BOOTSTRAP-TECH` 连续 3 次返回 `HTTP 409 ERR_EXEC_CONFLICT` 无法进 L3。
  - 修复：允许 `QA-FINAL` 额外依赖已声明在无环 `graph` 内的 `RUNTIME_TASK_ID`（`INTEG-RUNTIME`）。已实证 `TG-BOOTSTRAP-TECH` 成功变为 `DISPATCHED`，L2 与 L3 的 `plan_sha256` 严格一致（`32445edb...`），`TECH-001` 进入 L3 并启动真实执行。
- [x] **新版 UI 第一+二批核心项已上线（`v=7.2.1`）**（`frontend/` / `deliberation_frontend/` / `studio_frontend/` / `deliberation/step2_skeleton.py`）
  - L2 顶部统一行动条（`#l2-action-bar`）：G1 显式 HTML5/Godot 选栈卡片、G2 全宽置顶人话审批与「一键批准并立即开工」（折叠 28 条内部依赖）、真实 `AI 工作中 / 空闲待开工` 状态（消灭假 `RUNNING`）、建图 `deterministic_fallback` 常驻告警 + 重建图按钮；
  - L1 Step 2 首屏置顶「一局怎么玩 · 玩家流程体验」+ 4 拍体验路径条；争议点支持「直接采用这一方」「自己写定案 / 重改定案」（0 LLM，后端代码已就绪，重启后生效）+ FIFO 串行排队队列（卡片显示 `⏳ 排队中 / 处理中`）；
  - Studio 顶栏显示当前默认引擎胶囊（`HTML5` / `Godot4` / `WebTS`）。
- [x] **前后端轮询与阶段强对齐 + 常驻错误提示（`v=7.1.3`）**（`deliberation_frontend/app.js` / `styles.css` / `frontend/app.js` / `studio_frontend/app.js`）
  - L1 新增 5 秒后台轮询，刷新/重进始终以后端 `session.stage` 为唯一权威（不再被 `localStorage` 旧步骤盖掉）；顶栏显示 `版本 · 当前后端阶段 · 已同步 HH:MM:SS` / `后端离线`；兼容 `?project=` 与 `?project_id=`；`toast(msg, "err")` 改为常驻 + 带 `×` 手动关闭；独立 `/deliberation/`「送入制作」也真实调用交接并提供一键跳转链接。
  - L2 在 SSE 外新增 8 秒兜底轮询，自动发现并加载新推入项目。
  - Studio 外壳统一读取 URL query 与 hash 的 `layer / project / project_id`。

---

## 二、待解决清单（按优先级）

### P0 · 阻断/强误导体验

1. **L2 确认 G1 后状态显示 `RUNNING`，但实际上 0 派发、0 进度、0 API 调用**
   - 实证（`proj-040363`）：`.orchestrator/proj-040363/session_state.json` 显示 `project_state=RUNNING`，但 `published_plan=False`、`acceptance_basis=False`、`e1_e8_state.dispatched=0`、`active_job_id=None`。
   - 原因：G1（`GATE_G1_CONFIRMED`）只切了状态位为 `RUNNING`，没有真正派发任务或启动 G2 场景准备；UI 也没醒目告知「当前未派发，空闲等待你点击 XX 按钮」。
   - 建议改法：
     - 状态语义拆清：`RUNNING` 仅在真正有在途作业或已派发组时显示；否则明确显示 **「待准备验收场景 / 待派发开工」** 并给唯一醒目的主操作按钮；
     - 或在 G1 确认页直接提供「确认技术栈并立即准备验收场景 / 派发」一键按钮。

2. **L2 技术栈选择权不够显眼（用户不知道默认被锁定成了 `godot4-2d`）**
   - 实证：`proj-040363` 的 G1 记录 `engine_selection_source: "registry_explicit_default"`，直接沿用全局默认 `godot4-2d`（且 `godot4-2d` 需要 `mcp_required: true`），而本机其实已同时就绪 `html5-web` 和 `web-canvas-ts`（Node v24.21.0）。
   - 建议改法：在送入编排弹窗和 L2 顶部 G1 确认区直接展示清晰的 **HTML5 / Godot 4** 切换卡片（标注各自环境就绪状态、是否需要 MCP、是否适合 1 分钟小游戏），让用户显式点选而不是静默走全局默认。

3. **模型并发/账号态瞬时失效导致整步卡死（Step 3 & L2 架构师）**
   - 实证：
     - Step 3（`proj-040363`）：`auto/qwen3.8-max` 并发下超时（`>12s`）占满 `MAGPIE_MAX_CONCURRENCY=8` 槽位饿死其他专员；`auto/deepseek-v4.1-flash-max` 在中途变为 `HTTP 401`（Trae Global 登录过期）；`auto/mimo-v2.6-flash`、`auto/deepseek-v4-flash`、`auto/qwen3.8-flash` 触发 `HTTP 429`；
     - L2 建图：架构师 `auto/mimo-v2.6-pro` 返回 `HTTP 401: Unauthorized`，静默降级为 `deterministic_fallback`。
   - 建议改法：
     - Step 3 / Step 2 / L2 架构师遇到 `401 / 429 / 超时` 时自动换池内其他健康模型重试一次并写明原因，绝不静默卡死或默默降级；
     - 限制单模型最大并发占槽（如每模型最多 3~4 槽），避免单个慢模型饿死全网关 8 槽；
     - Step 3 改成按子任务流式/轮询展示真实进度（`系统 10/10 · 场景 3/5 · 文案包 · 回读 0/4`），不要只有一个笼统转圈文案，也不要把 33 次 LLM 调用塞进单次超长同步 HTTP 请求直到最后才落盘。

4. **L2 建图失败静默降级未在 UI 显著提示**
   - 实证：`architecture_plan.json.meta.source == "deterministic_fallback"` 且 `fallback_reason` 明确记录 `HTTP 401: Unauthorized` / `HTTP 502: Bad Gateway`，但用户在 L2 页面看不到这个原因。
   - 建议改法：当 `source === "deterministic_fallback"` 时在 L2 顶部拉出醒目告警条，展示原因并提供「换健康模型重新建图」按钮。

4.5. **L2 G2 待人工审批时，入口藏在侧栏且缺乏人话摘要，点「推进/派发」却甩出 30 条内部 `dispatch_blockers` 像报错**
   - 实证（`proj-040363`，job `82e105b3-f3ba-46c2-9212-53875d79471b`）：真正卡点只有一个 `scenario_approval_required: true`（G2 人工审批 `game/tests/scenarios/sys-001..010`），但前端把 G2 藏在右侧tab 里、只展示 raw YAML 路径与哈希（零人话/零视觉），还塞了 28 条 `TG-M02..TG-M29` 内部阻塞明细。
   - 用户明确质疑：**为什么要藏起来？为什么没有任何视觉/人话预览的验收 YAML 要人肉审核？**
   - 建议改法：
     - 若保留 G2 安全门（防止 AI 偷偷改判卷标准）：**必须弹窗/顶部高亮置顶**，用直白中文汇总「这 10 份考卷具体考玩家什么、怎么赢怎么输」，隐藏 28 条二级 `dispatch_blockers`；
     - 同时给创作者提供清晰的 **「全自动放行（记为 `auto_approver` 审计）」开关**，不强迫不懂 YAML 的人逐份肉眼审核。

4.6. **L2 `force_new_project` 切换引擎重加载后，L3 `_loaded_projects.json` 仍缓存旧引擎与旧 `plan_sha256` → 全部派发被 `HTTP 409 ERR_EXEC_CONFLICT` 拒收**
   - 实证（`proj-040363`）：L2 切为 `html5-web`（`plan_sha256: 32445edb...`），L3 `.execution_plane/_loaded_projects.json` 仍保留 `godot4-2d`（`observed_plan_sha256: 12004dbd...`），导致 `TG-BOOTSTRAP-TECH` 连失败 3 次（`E1_GROUP_DISPATCH_FAILED`），UI 却仍显示 `DISPATCH_PENDING` 而不拉出显眼冲突原因。
   - 建议改法：L2 重新加载/切引擎时同步通知 L3 刷新对应项目绑定与计划摘要，或在发生 `execution_plan_drift` / `409 ERR_EXEC_CONFLICT` 时在顶部行动条直接拉出红色常驻告警并给一键同步/重置按钮。

4.7. **L3 确定性构建/语法错误（`E8_BUILD_SMOKE_FAILED` / `SyntaxError`）竟然停下来等人工裁决，而且把报错折进 `<details>` 不弹窗**
   - 实证（`proj-040363`）：`contract_registry.js:104` 少写了一个逗号（`SyntaxError: missing ) after argument list`），总合流器退回后直接挂起 `pending_review (stage: total_reject)` 等人工填 4 项表单，上游 29 组全停摆，UI 只折着显示 `已退回 1`。
   - 建议改法：
     - 确定性构建/语法/测试失败（在预算与最大返工轮次内）应**自动打回给对应生产任务自修重跑**，绝不打断人类；
     - 真正需要人类介入的暂停项，**必须在顶部强制常驻红色阻断卡片/弹窗**，直接列出出错组名、具体报错文本与一键返工按钮。

4.8. **UI 信息噪音严重（截图实证，2026-12-28 02:15）**
   - 截图 1：`TG-BOOTSTRAP-TECH` 已经第 2 版合入通过，顶部仍糊着一整屏 **原始未格式化 JSON 字符串**（`最近总验收打回: {"status":"REJECTED",...}`），普通人完全看不懂且过期不消失；
   - 截图 3：执行层实时动态列表充斥无意义机器事件名（`proj-040363`、`exec_status`），没有任何进度条；
   - 用户明确提出全站只需突出 3 个核心信息：**① 现在的项目总进度（实时进度条 + 第 X/Y 组）**、**② 有没有需要人审核通过的地方（有就置顶，没有就隐藏）**、**③ 一整个项目的流程规划（编排层主视图）**。
   - 建议改法：
     - 彻底移除页面顶部的原始 `JSON.stringify(last_total_rejection)`（改放折叠工程日志里，且一旦该组通过合入就自动清除！）；
     - 过滤执行层动态里的 `proj-*` / `exec_status` 噪音事件，改成直白中文进度流水；
     - Studio/L2/L3 顶部统一常驻「项目实时总进度条（已完成 X / 31 组）」。

---

### P1 · L1 策划与交互体验

5. **Step 0 / Step 1 创意质量与死板模板问题**
   - 实证（`proj-040363` / `proj-6c32cc` / `proj-df2bf6`）：
     - 用户已给出明确组合（`1分钟增量小游戏 + 类似财富磨坊 + 穷光蛋恶龙 + 美漫像素风`），Step 0 仍默认选了 `diverge`（硬塞 5 张固定随机视角卡，产出「暗牌偷矿博弈」「词条嫁接炼金」「三轨走钢丝」等违背爽感目标的重机制），而不是走 `refine`「按原设细化填充」；
     - 美术风格已明确锁定「美漫像素风」，Step 1 仍强制套用 `鱼眼监控俯视` / `冷峻建筑剖面图` / `留白虚焦背景` / `极简符号体系` 推翻用户原设定；
     - 未充分理解参考游戏（如「财富磨坊」）的核心爽点循环（快速正反馈、数值滚动、短局重开冲动），且多次重抽视角体感固定死板。
   - 建议改法：
     - 当用户已明确「类型 + 核心设定/参考作 + 时长/画风」时默认推荐 **`refine`（忠于原设填充）**，并把「随机视角卡」降级为可选灵感提示而非硬性模具；
     - 显式抽取并锁定 `美术风格` 锚点：一旦锁定，禁止美术卡推翻画风，改为围绕该画风细分色板、线稿、爆金币/受击反馈与 UI 质感；
     - 显式抽取并强制约束 `时长`（如 1 分钟）：玩法卡必须围绕「3 秒上手 → 爽感反馈 → 指数爆发 → 结算想重开」微循环设计。

6. **Step 2 · 争议点（Pile B）缺乏直选、自改与串行排队**
   - 实证（`deliberation_frontend/app.js`）：
     - `OPEN` 状态下只有 3 个调 AI 的按钮（`折中处理` / `按核心方向拍板` / `让我二选一`），不能直接点左侧或右侧主张「直接采用这一方」，也不能自己写定案或重改已解决项；
     - 连续点击多个「折中处理」会并发打多个 POST 到后端，撞上 `_require_unchanged(base_token)` 直接报错。
   - 建议改法：
     - 前端加 FIFO 串行操作队列，连续点击自动排队逐个处理，对应卡片显示 `排队中… / 处理中…`；
     - 争议双方卡片加 **「直接采用这一方」**（0 LLM 即时定案 + 写 ADR），底部加 **「自己写定案 / 重改决定」** 输入框。

7. **Step 2 评审页与 Step 5 定稿前缺少显眼的「一局怎么玩 / 玩家流程体验」**
   - 实证：`core_loop_overview` 目前藏在 `<details class="summary-details">` 折叠区里，首屏只显示一句营销向 `ten_sec_store_pitch`。
   - 建议改法：在 Step 2 评审页和 Step 5 定稿页首屏直接展示 **`core_loop_overview` + 简洁 4 拍体验路径（开局 → 核心操作与反馈 → 爽点/风险抉择 → 结算与重开）**。

8. **白板设计图（「草图」）定位与预期不符**
   - 实证（`deliberation/design_boards.py`）：当前是 0-Token 确定性 SVG 静态信息框（文字排版进方框 + 便签），不是用户期待的带布局/控件/关卡结构的 UI 与关卡设计图。
   - 建议改法：重新明确并增强为真正的 **低保真 UI 线框原型 + 关卡/场景动线示意图**（或引入明确标注，后续视需求决定是否接可选生图模型）。

9. **模型中心连通性测试的持续维护**
   - 首次扫描/启用时应引导用户先跑一遍「⚡ 测通当前列表」；
   - 思考型模型探测应保足 `max_tokens`（避免只出 `<think>` 误判空内容），`auto/*` 动态账号过期（如 Trae Global `401`）需支持运行时失效回退与重新标红。

---

## 三、当前工作区实态快照（2026-12-28 00:44）

- 后台服务：`run_all.py`（自动识别 L3 `http` 绑定）运行于 `:8080`（Studio）/ `:8081`（L3），前端静态版本 `v=7.1.3`。
- 项目 `proj-040363`（恶龙打工记）：
  - L1：`FROZEN`（`v1.0.0`，`handoff/proj-040363/v1.0.0`）
  - L2：`PROJECT_LOADED` → `ARCHITECTURE_PLANNED`（因 `auto/mimo-v2.6-pro` 401 退回 `deterministic_fallback`）→ `GATE_G1_CONFIRMED`（`godot4-2d`，`registry_explicit_default`）→ 当前 `project_state=RUNNING` 但 **`dispatched=0`、`active_job_id=None`、`published_plan=False`**。
- 本机可用引擎插件：`godot4-2d`（当前全局默认，需 MCP）、`html5-web`（Node v24.21.0 已就绪，无需 MCP）、`web-canvas-ts`（Node v24.21.0 已就绪）。
- 近期已标失败/停用的模型：`auto/qwen3.8-max`、`auto/deepseek-v4.1-flash-max`、`auto/mimo-v2.6-flash`、`auto/deepseek-v4-flash`、`auto/qwen3.8-flash`（以及此前 15 个 `opencode-go/*` / `auto/gpt-*-luna` / 未登录 CLI）。

---

## 四、架构升级与实测待办（2026-12-28 06:18 新增 · 推进实态）

### P0 · 必须根治的硬缺陷

- [x] **彻底移除 L2 建图静默回退（`deterministic_fallback`）**（`orchestrator/architecture_planner.py`）
  - 已完成：`DEFAULT_ARCHITECT_CONFIG["fallback"]` 改为 `"error"`；`mode="api"` 遇错先通过 `ModelPoolStore.failover_failed_model(..., verify_probe=True)` 自动换健康模型重试（最多 2 次），仍失败显式抛 `ERR_ARCH_PLAN_FAILED` 停机，绝不静默出 29 块机械碎图（显式传 `fallback="deterministic"` 或 `mode="deterministic"/"off"` 仍向后兼容）。
- [x] **修复 Studio 静态路由白名单遗漏 `/agent_chat.js` 导致 L2/L3「多 Agent 实况室」404 不显示**（`studio/server.py`）
  - 已完成：补入 `"/agent_chat.js": "agent_chat.js"` 与明确 `application/javascript; charset=utf-8` MIME，并在代理层透传 `Range` / `Content-Range` / `Accept-Ranges`。
- [x] **修复审核弹窗 `#studio-attention-modal` 看不到图 / 听不到音频 Bug**（`studio_frontend/app.js`、`execution_plane/server.py`、`studio/server.py`）
  - 已完成：弹窗按 `attentionRenderedSig`（含 `bundle.key` / `attentionOpen` / `attentionBusy`）防抖跳过无变化 DOM 重建；`artifact-file` 支持 HTTP `Range` (`206 Partial Content`) 音频拖动与播放；移除 `image/svg+xml` 的 `sandbox` CSP 指令并为暗色卡片加棋盘格高对比底衬。
- [x] **修复并行波次中同工种非阻塞互斥导致假报错（「此工种的执行 AI 正忙」）**（`execution_plane/ai.py`、`execution_plane/server.py`）
  - 已完成：`ProjectWorkers.reserve()` 改为有界阻塞等待（默认 180s，`SE_EXEC_DISCIPLINE_WAIT_SEC` 可配），且 `autorun_wave` 自动选组强制保持剩余工种集合严格不相交。
- [x] **修复 `scenario_runner.py` / `scenario_replay.mjs` 数值比较符误判（`">1.0"` vs `1.25`）与参考日志 `DeliverableDraft` 列表型 `acceptance_criteria` 崩溃**（`se_contracts/scenario_runner.py`、`se_contracts/templates/scenario_replay.mjs`、`deliberation/schemas.py`）
  - 已完成：场景断言原生支持 `>`、`>=`、`<`、`<=`、`!=`、`==` 与 `MIN~MAX` 区间；L1 `DeliverableDraft` 自动归一 `["HARD", "..."]` 列表项（不动 L1 架构）。
- [x] **落地「模型配置与技术栈未选清楚时不准开始」全链路前置门禁**（`orchestrator/engine.py`、`frontend/app.js`、`deliberation_frontend/app.js`、`studio_frontend/app.js`、`README.md`）
  - 已完成：后端 `dispatch_ready_groups` / `prepare_scenarios` 校验 `ERR_ENGINE_NOT_SELECTED` 与 `ERR_MODEL_NOT_CONFIGURED`，前端 L1/L2/Studio 同步拦截并提示；规则已写入 `README.md` 顶部警示框。

### P0 · 树状思想 + 动态切片组件化编排（L2 + L3 协同落地）

- [x] **打通 L1 `tree_path` 树结构进入 L2 编排与 L3 执行，废除按工种（`by_kind`）硬拆切片**（`orchestrator/dag_builder.py`、`orchestrator/architecture_planner.py`）
  - 已完成：`build_arch_context` 传入 `tree_path` 与 `target_dev_hours`；`_split_oversized_modules` 优先按 `tree_path` 场景子树垂直切片内聚拆分；架构师提示词注入垂直切片、树距离耦合与工期缩放准则。
- [x] **基于「树距离（LCA 距离）」控制美术一致性与跨组参考上下文注入**（`orchestrator/dag_builder.py`、`execution_plane/_service_produce.py`）
  - 已完成：新增 `tree_lca_distance` 与 `apply_art_anchor_dependencies`（共享角色/美术锚点前置下游匹配 `ART` 任务）；L3 生产 `ART` 任务时自动从已合入总工程抽取 `style_anchor_reference`（≤4KB 母版 SVG/色板摘要）注入上下文；`AUD` 任务附带 0-Token `AUDIO.WAVEFORM.v1` 物理时长/前导静音检测。
- [ ] **最小人类交付单元收口为「完整可玩切片」+ 首个切片自带增量运行时入口 + 运行时音画同帧探针（`|Δt|≤50ms`）+ 切片定向修改 UI**（留待下一里程碑整体演进，当前已通过极速精简校验 `SE_EXEC_LEAN_VERIFY=1` 与单组秒检大幅提速）。

### P1 · 动态工期与 L1 质量升级（2026-12-28 14:40 更新）

- [x] **打通 L1 `target_dev_hours` 到 L2 编排上下文、快照与 UI 展示**（`deliberation/`、`orchestrator/engine.py`、`orchestrator/architecture_planner.py`、`frontend/app.js`）
  - 已完成：Step 0 工期设定随冻结交付包透传至 L2 `architecture_planner` 上下文、`e1_e8_state.json`、`get_session_snapshot` 及 L2 顶部 `⏱ 规定工期 Xh` 徽标（后续可进一步联动自动 `Q3→Q0` 减重）。
- [x] **L1 运行期自动探活切模容灾 + Step 3 异步细粒度实时子进度**（`deliberation/adapters/base.py`、`deliberation/engine.py`、`deliberation/server.py`、`deliberation/step3_tree_fill.py`、`deliberation_frontend/app.js`、`styles.css`）
  - 已完成：live 模式下遇 `401/429/502`/超时/空内容/无效 JSON 自动优先切同角色备用或调 `ModelPoolStore.failover_failed_model(..., verify_probe=True)` 探活切模重试（带并发去重锁、最多 2 次、mock 与临时测试目录严格隔离）；新增 `GET /api/projects/<pid>/step3/progress` 与 `POST /api/projects/<pid>/step3/fill {"async": true}`（`202` 非阻塞，同步调用 100% 向后兼容）；前端 Quiet Card Table 进度卡片实时展示 `系统 X/N · 场景 Y/M · 文案主笔 · 理解回读 Z/4`、活跃工种与自动切模记录（刷新页面自动续连）。
- [x] **L1 白板设计图升级为低保真 UI 线框原型 + 关卡/场景动线图**（`deliberation/design_boards.py`）
  - 已完成：保持 0-Token 确定性 SVG、`concept / screen / flow` 三图 ID 与 `human_notes` 便签兼容，升级为闭环核心循环图 + 重点/常规模块层级 + 工期徽标（`concept`）、16:9 视口外框 + 动态 HUD/判定条/安全区/底栏按钮/引线批注（`screen`）、大区泳道 + 缩略卡片 + 曲箭头转场 + 胜负出口（`flow`）。
- [x] **L1 统一规范 5 类 `tree_path` 树前缀体系 + Step 4 审计检查**（`deliberation/step3_tree_fill.py`、`deliberation/step4_auditor.py`、`orchestrator/dag_builder.py`）
  - 已完成：定义 `SHARED/CHAR/`、`SHARED/UI/`、`SHARED/AUDIO/`、`WORLD/`、`SYSTEMS/` 规范前缀与 `normalize_canonical_tree_path(...)` 归约清洗，写入 Step 3 提示词，Step 4 增设 `TREE_PATH_NON_CANONICAL` 告警检查，L2 `_ANCHOR_ART_PREFIXES` 对齐纳入 `SHARED/UI/` 精确 `reuse_group` 锚点匹配。
- [x] **L1 Step 0 / Step 1 锚点锁定与 `refine` 优先推荐**（`deliberation/step0_boundary.py`、`deliberation/step1_ideation.py`）
  - 已完成：自动提取并锁定 `美术风格`、`单局时长` 与 `对标参考游戏` 锚点；种子已明确 ≥2 类创意锚点时默认推荐 `refine`；Step 1 抽卡与融合提示词禁止推翻用户锁定的画风与单局微循环节奏。
- [x] **浏览器 6 连接 HTTP/1.1 SSE 死锁解除 + L3 `/live-status` 550 倍提速 + 全屏画布非阻塞**（`deliberation_frontend/app.js`、`studio_frontend/app.js`、`frontend/app.js`、`frontend/execution.js`、`frontend/architecture.js`、`execution_plane/server.py`、`execution_plane/_service_state.py`）
  - 已完成：移除 L1 空监听 `connectSSE`，按需开关 `liveSse`，隐藏 iframe 断开 SSE，L3 素材 `loading="lazy"` + `preload="none"`；`/live-status` 走轻量投影与缓存从 `2,100ms` 降至 `3.8ms`。
- [x] **根治 `project60` G2 JSON/场景连环报错 + `IN_IN_*` 输入污染 + `orchestrator_runtime.yaml` 清理 + L2 顶部 G2 阻断条误显**（`se_contracts/contracts_builder.py`、`se_contracts/scenario_policy.py`、`se_contracts/scenario_runner.py`、`orchestrator_runtime.yaml`、`orchestrator/architect_registry.py`、`frontend/app.js`）
  - 已完成：提取裸 `IN_*` 杜绝 `IN_IN_*`；解除输入驱动反向场景与恒真空跑的逻辑打架；不再短路吞掉覆盖率缺口；新增 `finish_reason` 截断感知与模型池探活切模；支持 `SE_SCENARIO_LEAN_MODE=1`；清理残留 `fallback: deterministic` 与硬编码 `fallback_model`。
- [x] **L3 三档切片检验去形式主义 + `EnginePlugin` 双引擎解耦 + 0-Token 复古音频合成器 + 构建语法报错自动返工 + L2 切引擎防 `409` `/reload-binding`**（`execution_plane/ai.py`、`execution_plane/_service_produce.py`、`execution_plane/server.py`、`execution_plane/asset_synth.py`、`execution_plane/integ_runtime.py`、`execution_plane/html_release_entry.py`、`engine_plugins/contracts.py`、`plugins/engines/html5-web/plugin.py`、`plugins/engines/godot4-2d/plugin.py`、`se_contracts/templates/rule_runtime.mjs`、`se_contracts/templates/html5_media_runtime.mjs`、`se_contracts/harness_bootstrap.py`、`orchestrator/_engine_dispatch.py`、`run_all.py`）
  - 已完成：`SE_EXEC_LEAN_VERIFY=1` 下 0-Token `dispatch`/`merge_ai` + 跳过 `ART/AUD/NAR` 纯文本 `AI.REVIEW.v1` 改走 0-Token SVG/WAV 物理硬检；`verify_playable_entry` 与 `get_runtime_media_guidance` 下沉进 `GameEnginePlugin`（HTML5/Godot 4 对等解耦）；22.05kHz 复古多音色 DSP 合成器已落地并重合成 `proj-040363` 全 78 WAV；`run_all.py` 默认开启 `SE_EXEC_LEAN_VERIFY=1` 与 `SE_SCENARIO_LEAN_MODE=1`。
- [x] **组内实测反馈修复：受管运行时文件归属校验、手动一键自动返工闭环、L3 加载/执行态与未入 L3 柔和引导卡 + 首屏提速**（`execution_plane/total_verify.py`、`execution_plane/release_evidence.py`、`execution_plane/server.py`、`frontend/app.js`、`frontend/execution.js`、`frontend/styles.css`、`studio_frontend/app.js`、`studio_frontend/styles.css`）
  - 已完成：补齐 `game/tools/rule_runtime.mjs` / `rule_runtime.gd`、`game/src/platform/rule_runtime.mjs` / `html5_media_runtime.mjs` 平台受管文件归属白名单，彻底消除 `TECH-001` 总合流 `unattributed_candidate_change` 误拒（未授权产物仍严格拦截）；打通 `force_rework_pending=True` + `reset_retries=True` 至后端与两处前端自动返工按钮（不再静默 0 事件卡 0/16，同时坚守 `SUSPENDED_REQ_DEFECT` 不盲目返工）；补齐 L3 顶栏流动条、首屏骨架卡、执行态脉冲+实时秒表横幅、按钮 spinner 与后端 `busy`/`active_autoruns`；`EXECUTION_ENTRY` 极速直连首屏 + `refreshAux` 非阻塞后台拉取，未进入 L3（404 `ERR_PROJECT_NOT_FOUND` 或 0 组待派发）改为 Quiet Card Table 柔和引导卡不再显示红框报错。

### P2 · 延后增强

- [ ] **接入真正多模态生图模型（如 Nano Banana / Gemini Image）替代文本手写 SVG，并配合母版样图 Reference Image 落盘角色一致性**（遵循用户明确指示：本阶段暂不接入生图大模型）。


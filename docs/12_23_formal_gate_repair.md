# formal 门禁 18 个失败模块复核

原始记录为 ../logs/gate_formal.log，125 模块 107 过，1222 ran / 11 skipped / 16 failures / 10 errors。以下只复跑原红模块。目录为文件快照，无 Git 元数据。归因依据是栈、可用的 d426279 文件、相邻 base / merged 快照与本地复测。未取得 d426279 全部文件，未独立运行该提交的完整门禁。

## 原 26 项归因与改动

以下测试模块均对应 tests/ 下同名 .py 文件。a 为本轮整合引入，b 为既有缺陷，c 为环境。b 中涉及引擎的测试受本机 Studio 默认 Godot 触发，修改限于明确依赖 Web 的测试。

|类别|原失败模块|项数|证据和处理|
|---|---|---:|---|
|a|test_finish_dispatch_rework、test_optimization_1222|4|与 d426279 同名文件比较，切换本地脚本引用时覆盖了原有入口夹具。恢复原版 press/release 推进终局、共享运行时导入和 HTML 按钮/状态更新。保留 tools 脚本引用和启用的脚本用例。|
|a|test_program_escalation|3|§8.6 新拦截命中 live_roster 的 narrative 与 total_qa 同模型，未进入 system 升级逻辑。仅在测试中指定独立的 total_qa 模型，保留原升级档、冲突和拒绝断言。|
|b（推定）|test_contract_execution|1|d426279 的 contract_checks 已含 verdict_owner，旧版 level2_qa 的 1200/1800 字切片会截断 JSON，原日志只剩 AUD-00。缺该提交完整 level2_qa，无法确定上游是否另修。se_contracts/level2_qa.py 的 mock 与模型路径均保留完整审计 JSON，增加解码、4 条 verdict 和 AC3 校验。长报告会增大。|
|b|test_decoupled_architecture、test_l26_rework_convergence、test_v63_selective_rework|5|Web 模板与默认 Godot 写域冲突。建项目时显式选择 web-canvas-ts，未扩大写域。|
|b|test_no_false_green、test_orchestrator_execution_bridge|3|TECH-001 Web 包被按 Godot 检查，提前在 E8_L1_FAILED 返回。明确选 Web，仍校验 TECH_ACCEPTED 与构建失败码。|
|b|test_orchestrator_v1、test_v67_l2_l3_joint_virtual|2|REST 载入和联调计划显式选择 Web，与原逐项路径断言一致。|
|b|test_execution_ai|1|Web 假产物在 Godot L1 被拦，只发生生产调用。固定 Web 后审校也被调用。|
|b|test_execution_remote、test_total_merger、test_qa_final_no_verdict|3|原日志已有 .gd，预期 .mjs。双 CLI 子进程使用临时注册表配置，合流工厂和服务会话固定 Web。最后一项原因为共享工厂中找不到 main.ts/main.js 导致 StopIteration，未修改该测试文件。|
|b|test_engine_plugins_godot_html|1|Linux 上无条件断言 Windows console 包装器。仅在模拟 Windows 覆盖路径处指定平台，并对完整路径做无条件校验。|
|c|test_model_pool|2|缺 .orchestrator/_qa_settings.json、.deliberation/_runtime_settings.json。|
|c|test_single_chain_release_e2e|1|缺 Chromium，无法实测浏览器入口。|

未调整 §8.1 回执、§8.6 独立性、入口门、引擎选择策略或实际模型配置。未读取或改写本地 orchestrator_runtime.yaml 来排障。无真实 API 或发布验证。

## 验证方法

使用 se-venv，每模块独立执行 `env -u GODOT_BIN -u SE_GODOT_EXECUTABLE python -m unittest tests.test_模块名`（模块名省略 test_），修订后按最后一次完整模块结果计数。沙箱拒绝 socket，沙箱外执行审批请求被拒。原 26 项中 test_execution_remote、test_orchestrator_v1、test_v67_l2_l3_joint_virtual 和插件探测 4 项在到达原断言前受阻。另 7 个套接字错误为本次环境新增。单独验证了临时注册表加载、L2 任务图与 L3 Web 写域一致、注入 scenario_replay.mjs，以及 Windows 模拟下的 console 路径、版本与缺 MCP 状态。HTTP、MCP 和双进程交互仍待可用套接字环境确认。

|模块|运行|通过|跳过|失败|错误|
|---|---:|---:|---:|---:|---:|
|test_contract_execution|12|12|0|0|0|
|test_decoupled_architecture|12|10|0|0|2|
|test_engine_plugins_godot_html|10|7|1|0|2|
|test_execution_ai|20|19|0|0|1|
|test_execution_remote|1|0|0|0|1|
|test_finish_dispatch_rework|10|10|0|0|0|
|test_l26_rework_convergence|12|12|0|0|0|
|test_model_pool|45|43|0|2|0|
|test_no_false_green|12|12|0|0|0|
|test_optimization_1222|21|21|0|0|0|
|test_orchestrator_execution_bridge|5|4|0|0|1|
|test_orchestrator_v1|11|10|0|0|1|
|test_program_escalation|14|14|0|0|0|
|test_qa_final_no_verdict|11|11|0|0|0|
|test_single_chain_release_e2e|1|0|0|0|1|
|test_total_merger|27|27|0|0|0|
|test_v63_selective_rework|11|9|0|0|2|
|test_v67_l2_l3_joint_virtual|2|1|0|0|1|
|合计|237|222|1|2|12|

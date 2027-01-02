"""信息流截断 / 预算上限注册表（Item 44/45 INV-4）。

职责边界
--------
本模块只管理**文本信息流**的字符上限（失败详情、返工反馈、审校/QA 摘录、整改清单、
QA-FINAL 投影、前端摘要、模型推理护栏等），按「信息流」命名，供各层共用同一口径。

与 ``se_llm/http_limits.py`` 的区分：
- ``se_llm/http_limits.py`` 负责 HTTP/SSE **传输层字节**预算（请求体、桥接载荷、
  原始 SSE 信封与有效正文的字节上限）。
- 本模块负责经过解析后的**业务文本字符**上限；两者单位与作用面都不同，不要互相引用。

使用约定（Wave 0 护栏）
-----------------------
1. 本文件只注册**当前仓库既有上限值**，不改变任何现有行为；值必须与来源保持一致，
   后续 Wave 的调用点迁移只允许引用这里的常量，不再新增裸数字截断。
2. 统一裁剪函数 :func:`clip_head_tail` 保留头部（定位/首因）与尾部（断言尾/修复建议），
   并在中间插入显式标记，结果总长度不超过 ``limit``。
3. 查询接口：:func:`get_limit` / :func:`maybe_limit` / :func:`limits_snapshot`。
4. 新增上限必须先在复盘报告 / Item44 中找到依据，再登记到 ``LIMITS``；
   ``tests/test_invariants_registry_and_lint.py`` 会扫描裸截断并检查注册表自洽。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

# ---------------------------------------------------------------------------
# 信息流 A：审校 / QA / 联调摘录预算（字符）
# ---------------------------------------------------------------------------
#: 单组 AI.REVIEW 单文件摘录上限（execution_plane/artifacts.py:23）
REVIEW_EXCERPT_PER_FILE_CHARS = 64000
#: 单组 AI.REVIEW 总摘录预算（execution_plane/artifacts.py:24）
REVIEW_EXCERPT_TOTAL_CHARS = 160000
#: artifact 内联 text 字段上限，超限保留 content_b64（execution_plane/artifacts.py:20）
ARTIFACT_TEXT_EMBED_CHARS = 65536
#: 契约绑定 L2 QA / QA-FINAL 摘录单文件上限（se_contracts/level2_qa.py:3437）
L2_QA_KEY_ENTRY_EXCERPT_CHARS = 64000
#: 契约绑定 L2 QA / QA-FINAL 摘录总预算（se_contracts/level2_qa.py:3438）
L2_QA_EXCERPT_TOTAL_CHARS = 160000
#: 无 output_contract 的 L2 审阅回退单文件预算（se_contracts/level2_qa.py:1447，T-1）
L2_QA_FALLBACK_EXCERPT_PER_FILE_CHARS = 12000
#: 无 output_contract 的 L2 审阅回退总预算（se_contracts/level2_qa.py:1448，T-1）
L2_QA_FALLBACK_EXCERPT_TOTAL_CHARS = 60000
#: L2 QA 传输/上游错误摘要默认上限（se_contracts/level2_qa.py:103）
L2_QA_ERROR_DETAIL_CHARS = 1200
#: L2 QA 上游错误明细上限（se_contracts/level2_qa.py:163）
L2_QA_UPSTREAM_ERROR_DETAIL_CHARS = 4000
#: L2 QA 分片合并 notes 上限（se_contracts/level2_qa.py:2691）
L2_QA_SHARD_NOTES_CHARS = 1500
#: L2 QA 运行时入口依赖/HTML 引用解析单文件读取上限（se_contracts/level2_qa.py）
L2_QA_RUNTIME_ENTRY_READ_CHARS = 200000
#: QA-FINAL 全库终检摘录总预算（字符，se_contracts/level2_qa.py）
L2_QA_FINAL_EXCERPT_TOTAL_CHARS = 220000
#: QA-FINAL Tier 1（叙事/生成索引/package.json）保底字符预算，防止被 Tier 0 饿死
L2_QA_FINAL_TIER1_RESERVE_CHARS = 48000
#: QA-FINAL SVG 资产结构化摘要文本片段上限（字符）
L2_QA_SVG_SUMMARY_SNIPPET_CHARS = 400
#: QA-FINAL SVG 资产结构化摘要最多提取的可见 <text> 标签数
L2_QA_SVG_MAX_TEXT_LABELS = 16
#: QA-FINAL SVG 资产解析单文件最大读取字节数
L2_QA_SVG_MAX_READ_BYTES = 262144
#: QA-FINAL 受管平台文件哈希核验单文件最大读取字节数
L2_QA_MANAGED_FILE_MAX_READ_BYTES = 262144
#: INTEG 参考摘录第一段：单文件上限（execution_plane/integ_runtime.py:1036）
INTEG_REF_PER_FILE_CHARS = 64000
#: INTEG 参考摘录第一段：JSON 结构摘要单文件上限（integ_runtime.py:1037）
INTEG_REF_JSON_SUMMARY_CHARS = 6000
#: INTEG 参考摘录第一段：总预算（integ_runtime.py:1038）
INTEG_REF_TOTAL_CHARS = 96000
#: INTEG 参考摘录第一段：只读 JSON 总预算（integ_runtime.py:1039）
INTEG_REF_READONLY_JSON_CHARS = 16000
#: INTEG 参考摘录第一段：只读源码保底（integ_runtime.py:1040）
INTEG_REF_READONLY_SOURCE_FLOOR_CHARS = 4000
#: INTEG 参考摘录第一段：写域总预算（integ_runtime.py:1041-1043）
INTEG_REF_WRITE_DOMAIN_CHARS = 76000
#: INTEG 参考摘录第二段：总预算（execution_plane/_service_produce.py:118，T-3）
INTEG_REF_PRODUCE_TOTAL_CHARS = 88000
#: INTEG 参考摘录第二段：反馈点名 / 主入口单文件上限（_service_produce.py:119）
INTEG_REF_NAMED_FILE_CHARS = 64000
#: INTEG 参考摘录第二段：未点名辅助文件上限（_service_produce.py:120）
INTEG_REF_AUX_FILE_CHARS = 3200
#: INTEG 参考摘录第二段：优先级保底（_service_produce.py:121）
INTEG_REF_PRIORITY_FLOOR_CHARS = 2400
#: INTEG 参考摘录第二段：只读 JSON 保底（_service_produce.py:122）
INTEG_REF_READONLY_JSON_RESERVE_CHARS = 12000
#: INTEG 参考摘录第二段：只读 JSON 单文件上限（_service_produce.py:123）
INTEG_REF_READONLY_JSON_FILE_CHARS = 6000
#: INTEG 返工上下文：上一版被拒候选产物完整内容预算（失败文件优先完整，其余按预算；
#: 超出时其余文件提供差异摘要，提示词不再误称截断条目为完整原文）
INTEG_REWORK_FULL_FILES_CHAR_BUDGET = 120000
#: INTEG 返工上下文：上一版与更早版本/基线差异摘要的总字符上限
INTEG_REWORK_DIFF_CHAR_BUDGET = 12000
#: R-03 修复补丁总字符上限（execution_plane/repair.py:29，T-2 / B-04；B 轨同步放宽到 140000）
REPAIR_PATCH_TOTAL_CHARS = 140000
#: R-03 修复审计视图原因上限（execution_plane/repair.py:43）
REPAIR_AUDIT_REASON_CHARS = 600
#: R-03 修复模型输入原因上限（execution_plane/repair.py:46）
REPAIR_MODEL_INPUT_REASON_CHARS = 4000

# ---------------------------------------------------------------------------
# 信息流 B：构建 / 冒烟失败详情 → 生产者反馈
# ---------------------------------------------------------------------------
#: 模板层测试失败详情上限（templates/run_smoke_tests.mjs:20、web_canvas_ts_run_tests.mjs:22）
SMOKE_TEST_OUTPUT_CHARS = 2000
#: HTML5 模板场景回放错误上限（templates/run_smoke_tests.mjs:406，T-5 / T-10）
SMOKE_SCENARIO_ERROR_CHARS = 300
#: 构建/冒烟失败汇总摘要上限（se_contracts/integration_workspace.py:595）
SMOKE_FAILURE_DETAIL_CHARS = 4000
#: 反馈裁剪默认上限（execution_plane/_service_produce.py:177）
FEEDBACK_DEFAULT_CHARS = 600
#: 总合流 build 失败反馈抽取上限（_service_produce.py:294/300）
FEEDBACK_BUILD_FAILURE_CHARS = 2000
#: 总合流 finding detail 反馈抽取上限（_service_produce.py:375）
FEEDBACK_FINDING_DETAIL_CHARS = 700
#: 总合流 finding suggested_fix 反馈抽取上限（_service_produce.py:383）
FEEDBACK_FINDING_FIX_CHARS = 400
#: 总合流 real-entry 失败反馈抽取上限（_service_produce.py:464）
FEEDBACK_REAL_ENTRY_CHARS = 700
#: 进入生产者 previous_feedback 的总合流反馈总上限（_service_produce.py:107）
FEEDBACK_TOTAL_REJECTION_CHARS = 8000
#: QA-FINAL 整改清单 JSON 总上限（execution_plane/_service_total.py:73）
QA_FINAL_CHECKLIST_JSON_CHARS = 64000
#: QA-FINAL 整改清单 findings 条数上限（_service_total.py:74）
QA_FINAL_CHECKLIST_FINDINGS_ITEMS = 12
#: QA-FINAL 整改清单 reason 上限（_service_total.py:75）
QA_FINAL_CHECKLIST_REASON_CHARS = 2000
#: QA-FINAL 整改清单 detail 上限（_service_total.py:76）
QA_FINAL_CHECKLIST_DETAIL_CHARS = 1000
#: QA-FINAL 整改清单 suggested_fix 上限（_service_total.py:77）
QA_FINAL_CHECKLIST_FIX_CHARS = 700
#: QA-FINAL 整改清单 path 上限（_service_total.py:78）
QA_FINAL_CHECKLIST_PATH_CHARS = 240
#: QA-FINAL 整改清单 category 上限（_service_total.py:79）
QA_FINAL_CHECKLIST_CATEGORY_CHARS = 80
#: reject_total 人工原因 API 上限（_service_total.py:926）
QA_REJECT_REASON_CHARS = 2000
#: 总合流退回 proposal reason 上限（_service_total.py:1657）
REWORK_PROPOSAL_REASON_CHARS = 4096
#: 单组审校/返工原因上限（_service_review.py:1323）
GROUP_REVIEW_REASON_CHARS = 2000
#: 人工 disposition guidance 上限（_service_review.py:120）
DISPOSITION_GUIDANCE_CHARS = 2000
#: override_model 字符串上限（_service_review.py:135）
OVERRIDE_MODEL_CHARS = 256
#: AI.REVIEW 说明保留上限（execution_plane/ai.py:243）
AI_REVIEW_NOTE_CHARS = 12000
#: L1 失败检查反馈拼接上限（execution_plane/_service_helpers.py:192）
L1_FAILURE_FEEDBACK_CHARS = 1500
#: 修复审计 detail 上限（_service_helpers.py:416）
REPAIR_AUDIT_DETAIL_CHARS = 400
#: 合约检查 evidence 上限（se_contracts/contract_checks.py:265）
CONTRACT_CHECK_DETAIL_CHARS = 500
#: 合约强度 QA 摘录上限（se_contracts/contract_checks.py:398）
CONTRACT_CHECK_EVIDENCE_CHARS = 300
#: 场景回放 run_log 非全量上限（se_contracts/scenario_runner.py:2967）
SCENARIO_REPLAY_LOG_CHARS = 4000
#: 失败指纹归一化文本上限（execution_plane/rework.py:280）
FAILURE_FINGERPRINT_TEXT_CHARS = 400

# ---------------------------------------------------------------------------
# 信息流 C：QA-FINAL 投影 / 人工可见证据（字符与条数）
# ---------------------------------------------------------------------------
#: QA-FINAL 投影 l2_findings 条数上限（execution_plane/total_merger.py:634，T-6）
QA_FINAL_PROJECTION_FINDINGS_ITEMS = 25
#: QA-FINAL 投影 l2 notes 条数上限（total_merger.py:635，T-6）
QA_FINAL_PROJECTION_NOTES_ITEMS = 10
#: QA-FINAL 投影单条 note 字符上限（total_merger.py:636，T-6）
QA_FINAL_PROJECTION_NOTE_CHARS = 300
#: QA-FINAL 投影 summary 字符上限（total_merger.py:637，T-6）
QA_FINAL_PROJECTION_SUMMARY_CHARS = 600
#: /live-status 总合流失败 raw_detail 上限（execution_plane/server.py:7093）
QA_FINAL_RAW_DETAIL_CHARS = 1200
#: 03 页终检打回原因预填上限（frontend/execution.js:760）
UI_REJECT_REASON_CHARS = 1950
#: 03 页终检打回原因 findings 条数上限（frontend/execution.js:755）
UI_REJECT_REASON_FINDINGS_ITEMS = 8
#: 03 页总驳回/终检 finding 单条上限（frontend/execution.js:705/757）
UI_REJECT_FINDING_CHARS = 220
#: 03 页总驳回横幅摘要上限（frontend/execution.js:709）
UI_TOTAL_REJECTION_SUMMARY_CHARS = 600
#: 03 页总驳回横幅 findings 条数上限（frontend/execution.js:701）
UI_TOTAL_REJECTION_FINDINGS_ITEMS = 4
#: Studio 终检弹窗 findings 条数上限（studio_frontend/app.js:4681）
STUDIO_QA_FINDINGS_ITEMS = 3
#: Studio 终检弹窗 finding 上限（studio_frontend/app.js:4687）
STUDIO_QA_FINDING_CHARS = 180
#: Studio 终检弹窗建议修复上限（studio_frontend/app.js:4687）
STUDIO_QA_FIX_CHARS = 120

# ---------------------------------------------------------------------------
# 信息流 D：模型推理护栏 / 输出预算
# ---------------------------------------------------------------------------
#: 流式调用默认推理字符护栏（se_llm/http_client.py:264，T-12）
REASONING_GUARD_STREAM_CHARS = 120000
#: 非流式 / 显式默认推理字符护栏（se_llm/http_client.py:267）
REASONING_GUARD_DEFAULT_CHARS = 36000
#: L3 effective 推理字符护栏下限（execution_plane/ai.py:220）
REASONING_GUARD_L3_MIN_CHARS = 48000
#: L3 effective 推理字符护栏上限（execution_plane/ai.py:225）
REASONING_GUARD_L3_MAX_CHARS = 80000
#: 单 token 折算推理字符比例（execution_plane/ai.py:224）
REASONING_GUARD_CHARS_PER_TOKEN = 2
#: L3 默认输出 token 预算（execution_plane/ai.py:199）
MODEL_MAX_TOKENS_DEFAULT = 49152
#: L3 复杂多文件输出 token 预算（execution_plane/ai.py:227）
MODEL_MAX_TOKENS_COMPLEX = 32768
#: L2 QA 默认输出 token 预算（orchestrator/verifier/qa_client.py:41）
L2_QA_MAX_TOKENS_DEFAULT = 24576
#: L2 QA 硬上限输出 token 预算（orchestrator/verifier/qa_client.py:42）
L2_QA_MAX_TOKENS_HARD_CAP = 32768

#: 工具门禁：单个失败测试模块输出打印上限（tools/test_gate.py:_failure_details）
TEST_GATE_FAILURE_OUTPUT_CHARS = 20000

# ---------------------------------------------------------------------------
# 信息流 E：真实入口浏览器用例步骤上限（A 轨新增，release_contract / html_release_entry 共用）
# ---------------------------------------------------------------------------
#: 单个浏览器入口用例最大步骤数（execution_plane/release_contract.py）
MAX_BROWSER_CASE_STEPS = 32
#: 单步重复动作次数上限（release_contract.BrowserStep.repeat、entry_contract 重复点击）
MAX_BROWSER_STEP_REPEAT = 64
#: 单步等待毫秒上限（release_contract.BrowserStep.wait_ms、html_release_entry 等待）
MAX_BROWSER_STEP_WAIT_MS = 5000
#: 派生多步入口用例未显式声明节奏时的通用默认每击间隔（ms）：避免 10ms 级盲点连击
#: 把实时玩法打成脱靶重置循环，同时让 64 击默认用例总等待保持在浏览器门预算内。
#: 项目特定节奏必须经 G2 冻结场景包 entry_playback 或发布合同步骤显式声明。
DEFAULT_BROWSER_REPEAT_WAIT_MS = 200
#: 真实入口浏览器用例总超时上限（秒）：按步骤声明的 wait_before_ms/wait_ms×repeat
#: 计算预算并封顶，避免显式长等待被固定 30s 超时误杀，也避免无界阻塞发布门。
MAX_BROWSER_CASE_TIMEOUT_SEC = 300

# ---------------------------------------------------------------------------
# 信息流 F：模型容错 / 授权自愈上限
# ---------------------------------------------------------------------------
#: 单次 producer 失败后项目内模型临时冷却时长（秒），不污染全局模型池
MODEL_FAILOVER_COOLDOWN_SEC = 600
#: 项目内模型冷却表最大条目数（有界内存表）
MODEL_FAILOVER_COOLDOWN_MAX_ENTRIES = 256
#: 授权过期且上游回执合法变更时的自动续签次数上限（F-04）
MAX_AUTO_AUTHORIZATION_RENEWALS = 8

# ---------------------------------------------------------------------------
# 信息流 G：统一视觉风格契约 / 美术资产清单 / 媒体宿主绘制遥测（Item 46 Phase 1A）
# ---------------------------------------------------------------------------
#: 注入 TECH-001 / ART / INTEG-RUNTIME / QA-FINAL 上下文的视觉契约压缩字符上限
VISUAL_CONTRACT_CONTEXT_CHARS = 2000
#: 视觉契约渲染依据（render_mode_rationale）在上下文压缩副本中的字符上限
VISUAL_THEME_RATIONALE_CHARS = 160
#: 透传到 INTEG-RUNTIME / QA-FINAL 的精简 art_global_constraints 摘要总字符上限
ART_GLOBAL_CONSTRAINTS_SUMMARY_CHARS = 600
#: art_global_constraints 摘要单字段值字符上限
ART_GLOBAL_CONSTRAINTS_VALUE_CHARS = 200
#: INTEG-RUNTIME 参考摘录中 art_manifest_compact 的最大资产条目数
ART_MANIFEST_COMPACT_MAX_ENTRIES = 128
#: INTEG-RUNTIME 参考摘录中 art_manifest_compact 的总字符预算
ART_MANIFEST_COMPACT_CHARS = 8000
#: art_manifest_compact 单条资产 binds/when 摘要字符上限
ART_MANIFEST_BINDS_CHARS = 80
#: art_manifest_compact 单条资产单个字段字符上限
ART_MANIFEST_FIELD_CHARS = 120
#: HTML5 媒体宿主 window.__SE_RUNTIME_TELEMETRY__.drawnAssets 有界去重上限
HTML5_DRAWN_ASSETS_TELEMETRY_MAX = 128
#: WCAG 对比度基线（千分比整数登记，4.5:1 -> 450）
VISUAL_CONTRAST_NORMAL_TEXT_MIN_PERMILLE = 450
#: WCAG 大字对比度基线（3.0:1 -> 300）
VISUAL_CONTRAST_LARGE_TEXT_MIN_PERMILLE = 300
#: WCAG UI 控件/强调色对比度基线（3.0:1 -> 300）
VISUAL_CONTRAST_UI_CONTROL_MIN_PERMILLE = 300
#: 编译期确定性色板对比度校准的最大迭代步数
VISUAL_PALETTE_ADJUST_ITERATIONS = 24

# ---------------------------------------------------------------------------
# 信息流 H：Item 46 Phase 1B 关键帧采集 / 8 项 L1 视觉硬门 / render_mode 探针
# ---------------------------------------------------------------------------
#: 标准关键帧截图视口（宽度 / 高度）
VISUAL_CAPTURE_VIEWPORT_WIDTH = 1280
VISUAL_CAPTURE_VIEWPORT_HEIGHT = 720
#: 关键帧采集默认总超时（秒）
VISUAL_CAPTURE_TIMEOUT_SEC_DEFAULT = 30
#: 首屏渲染稳定后的额外等待（毫秒）
VISUAL_CAPTURE_SETTLE_WAIT_MS = 350
#: 状态切换动作后的标准等待（毫秒）
VISUAL_CAPTURE_STEP_WAIT_MS = 220
#: 连续交互步进的短等待（毫秒）
VISUAL_CAPTURE_SHORT_WAIT_MS = 120
#: 首次交互反馈帧的短等待（毫秒，捕捉瞬态反馈峰值）
VISUAL_CAPTURE_FEEDBACK_WAIT_MS = 90
#: 单次采集最大交互尝试步数
VISUAL_CAPTURE_MAX_INTERACTION_STEPS = 12
#: 单次采集最大关键帧数量（ready/playing/feedback/terminal 等）
VISUAL_CAPTURE_MAX_FRAMES = 5
#: drawImage 只读观测探针（重定向到老成品）最大唯一绘制记录数
VISUAL_DRAWIMAGE_PROBE_MAX = 256
#: 采集 DOM 遥测时单条可见文本最大保留字符数
VISUAL_CAPTURE_TEXT_CHARS = 240
#: 单帧 DOM 遥测可见文本节点上限
VISUAL_CAPTURE_DOM_MAX_TEXTS = 256
#: 单帧 DOM 遥测交互控件上限
VISUAL_CAPTURE_DOM_MAX_CONTROLS = 80
#: 单帧 DOM 遥测背景色块区域上限
VISUAL_CAPTURE_DOM_MAX_BACKGROUNDS = 80
#: VIS.NON_BLANK：非主导底色像素占比允许区间（千分比，[20, 960] 即 [2%, 96%]）
VISUAL_NON_BLANK_MIN_RATIO_PERMILLE = 20
VISUAL_NON_BLANK_MAX_RATIO_PERMILLE = 960
#: 判定非背景像素时与主导底色的单通道颜色容差
VISUAL_NON_BLANK_COLOR_TOLERANCE = 10
#: VIS.ASPECT_AND_SCALE：非背景精灵最大宽高比畸变（千分比，1450 = 1.45x）
VISUAL_ASPECT_MAX_DISTORTION_PERMILLE = 1450
#: VIS.ASPECT_AND_SCALE：真实绘制最小边长（像素）
VISUAL_DRAWN_MIN_PX = 12
#: VIS.STATE_VISUAL_DIFF：相邻关键状态舞台像素变化占比下限（千分比，2 = 0.2%）
VISUAL_STATE_DIFF_MIN_RATIO_PERMILLE = 2
#: VIS.STATE_VISUAL_DIFF：像素差异判定单通道容差
VISUAL_STATE_DIFF_TOLERANCE = 12
#: VIS.PALETTE_COHERENCE：未授权反向极性色块大面积占比阈值（千分比，80 = 8%）
VISUAL_PALETTE_UNEXPECTED_AREA_RATIO_PERMILLE = 80
#: VIS.PALETTE_COHERENCE：顶栏/顶部 chrome 判定最小宽度占比（千分比，400 = 40%）
VISUAL_PALETTE_CHROME_MIN_WIDTH_RATIO_PERMILLE = 400
#: VIS.PALETTE_COHERENCE：顶栏/顶部 chrome 判定最大起始 Y 占比（千分比，250 = 25%）
VISUAL_PALETTE_CHROME_MAX_Y_RATIO_PERMILLE = 250
#: VIS.PALETTE_COHERENCE：顶栏/顶部 chrome 判定最小高度（像素）
VISUAL_PALETTE_CHROME_MIN_HEIGHT_PX = 20
#: 明暗极性判定：深色上限 / 浅色下限（千分比）
VISUAL_PALETTE_DARK_LUMINANCE_MAX_PERMILLE = 350
VISUAL_PALETTE_LIGHT_LUMINANCE_MIN_PERMILLE = 650
#: WCAG 大字像素阈值：普通字 >=24px 或粗体 >=18px
VISUAL_LARGE_TEXT_MIN_PX = 24
VISUAL_LARGE_TEXT_BOLD_MIN_PX = 19
#: 文本越界/截断判定容差（像素）
VISUAL_CLIP_OVERFLOW_TOLERANCE_PX = 2
#: QA-FINAL visual_report 内保留的关键帧摘要上限
VISUAL_QA_REPORT_MAX_FRAMES = 8

# ---------------------------------------------------------------------------
# 信息流 I：Item 46 Phase 2 多模态 VLM 视觉评审 / 分级阻断 / 防死循环护栏
# ---------------------------------------------------------------------------
#: 单次 VLM 看图评审最多附带的关键帧数量
VISUAL_VLM_MAX_FRAMES = 5
#: 发给 VLM 的单张关键帧长边最大像素（超限在 Pillow 可用时等比缩放）
VISUAL_VLM_IMAGE_MAX_EDGE_PX = 1024
#: 单次 VLM 看图评审全部图片原始字节总预算（512 KiB）
VISUAL_VLM_MAX_TOTAL_BYTES = 524288
#: 单张图片压缩前后的推荐单图字节上限（256 KiB）
VISUAL_VLM_MAX_SINGLE_IMAGE_BYTES = 262144
#: 视觉打磨/返工默认上限轮数（超限仍 P0 转 WAITING_DISPOSITION 人工裁决）
VISUAL_VLM_MAX_POLISH_ROUNDS = 2
#: 全项目视觉打磨/返工硬顶轮数（配置不可突破）
VISUAL_VLM_HARD_MAX_ROUNDS = 3
#: 单调收敛熔断最小均分提升阈值（千分比：300 = 0.3 分）
VISUAL_VLM_MIN_SCORE_GAIN_MILLIS = 300
#: VLM 看图评审默认温度（千分比：100 = 0.1，抑制审美采样漂移）
VISUAL_VLM_TEMPERATURE_MILLIS = 100
#: VLM 看图评审单次请求超时上限（秒）
VISUAL_VLM_TIMEOUT_SEC = 90
#: VLM 看图评审输出最大 token 预算
VISUAL_VLM_MAX_TOKENS = 4096
#: 1x1 PNG 视觉能力探针超时上限（秒）
VISUAL_VLM_PROBE_TIMEOUT_SEC = 15
#: 单轮 VLM 评审最多保留的缺陷条数
VISUAL_VLM_MAX_DEFECTS = 24
#: VLM 缺陷文本字段（issue / concrete_fix / target_file_hint）单字段字符上限
VISUAL_VLM_TEXT_FIELD_CHARS = 500
#: VLM 评审摘要（summary）字符上限
VISUAL_VLM_SUMMARY_CHARS = 1200
#: QA-FINAL 历史视觉轮次扫描最大条数
VISUAL_VLM_HISTORY_SCAN_LIMIT = 20

# ---------------------------------------------------------------------------
# 注册表与查询
# ---------------------------------------------------------------------------
#: 信息流上限注册表：名称 -> 上限值（与上方模块常量一一对应）。
LIMITS: Dict[str, int] = {
    "REVIEW_EXCERPT_PER_FILE_CHARS": REVIEW_EXCERPT_PER_FILE_CHARS,
    "REVIEW_EXCERPT_TOTAL_CHARS": REVIEW_EXCERPT_TOTAL_CHARS,
    "ARTIFACT_TEXT_EMBED_CHARS": ARTIFACT_TEXT_EMBED_CHARS,
    "L2_QA_KEY_ENTRY_EXCERPT_CHARS": L2_QA_KEY_ENTRY_EXCERPT_CHARS,
    "L2_QA_EXCERPT_TOTAL_CHARS": L2_QA_EXCERPT_TOTAL_CHARS,
    "L2_QA_FALLBACK_EXCERPT_PER_FILE_CHARS": L2_QA_FALLBACK_EXCERPT_PER_FILE_CHARS,
    "L2_QA_FALLBACK_EXCERPT_TOTAL_CHARS": L2_QA_FALLBACK_EXCERPT_TOTAL_CHARS,
    "L2_QA_ERROR_DETAIL_CHARS": L2_QA_ERROR_DETAIL_CHARS,
    "L2_QA_UPSTREAM_ERROR_DETAIL_CHARS": L2_QA_UPSTREAM_ERROR_DETAIL_CHARS,
    "L2_QA_SHARD_NOTES_CHARS": L2_QA_SHARD_NOTES_CHARS,
    "L2_QA_RUNTIME_ENTRY_READ_CHARS": L2_QA_RUNTIME_ENTRY_READ_CHARS,
    "L2_QA_FINAL_EXCERPT_TOTAL_CHARS": L2_QA_FINAL_EXCERPT_TOTAL_CHARS,
    "L2_QA_FINAL_TIER1_RESERVE_CHARS": L2_QA_FINAL_TIER1_RESERVE_CHARS,
    "L2_QA_SVG_SUMMARY_SNIPPET_CHARS": L2_QA_SVG_SUMMARY_SNIPPET_CHARS,
    "L2_QA_SVG_MAX_TEXT_LABELS": L2_QA_SVG_MAX_TEXT_LABELS,
    "L2_QA_SVG_MAX_READ_BYTES": L2_QA_SVG_MAX_READ_BYTES,
    "L2_QA_MANAGED_FILE_MAX_READ_BYTES": L2_QA_MANAGED_FILE_MAX_READ_BYTES,
    "INTEG_REF_PER_FILE_CHARS": INTEG_REF_PER_FILE_CHARS,
    "INTEG_REF_JSON_SUMMARY_CHARS": INTEG_REF_JSON_SUMMARY_CHARS,
    "INTEG_REF_TOTAL_CHARS": INTEG_REF_TOTAL_CHARS,
    "INTEG_REF_READONLY_JSON_CHARS": INTEG_REF_READONLY_JSON_CHARS,
    "INTEG_REF_READONLY_SOURCE_FLOOR_CHARS": INTEG_REF_READONLY_SOURCE_FLOOR_CHARS,
    "INTEG_REF_WRITE_DOMAIN_CHARS": INTEG_REF_WRITE_DOMAIN_CHARS,
    "INTEG_REF_PRODUCE_TOTAL_CHARS": INTEG_REF_PRODUCE_TOTAL_CHARS,
    "INTEG_REF_NAMED_FILE_CHARS": INTEG_REF_NAMED_FILE_CHARS,
    "INTEG_REF_AUX_FILE_CHARS": INTEG_REF_AUX_FILE_CHARS,
    "INTEG_REF_PRIORITY_FLOOR_CHARS": INTEG_REF_PRIORITY_FLOOR_CHARS,
    "INTEG_REF_READONLY_JSON_RESERVE_CHARS": INTEG_REF_READONLY_JSON_RESERVE_CHARS,
    "INTEG_REF_READONLY_JSON_FILE_CHARS": INTEG_REF_READONLY_JSON_FILE_CHARS,
    "INTEG_REWORK_FULL_FILES_CHAR_BUDGET": INTEG_REWORK_FULL_FILES_CHAR_BUDGET,
    "INTEG_REWORK_DIFF_CHAR_BUDGET": INTEG_REWORK_DIFF_CHAR_BUDGET,
    "REPAIR_PATCH_TOTAL_CHARS": REPAIR_PATCH_TOTAL_CHARS,
    "REPAIR_AUDIT_REASON_CHARS": REPAIR_AUDIT_REASON_CHARS,
    "REPAIR_MODEL_INPUT_REASON_CHARS": REPAIR_MODEL_INPUT_REASON_CHARS,
    "SMOKE_TEST_OUTPUT_CHARS": SMOKE_TEST_OUTPUT_CHARS,
    "SMOKE_SCENARIO_ERROR_CHARS": SMOKE_SCENARIO_ERROR_CHARS,
    "SMOKE_FAILURE_DETAIL_CHARS": SMOKE_FAILURE_DETAIL_CHARS,
    "FEEDBACK_DEFAULT_CHARS": FEEDBACK_DEFAULT_CHARS,
    "FEEDBACK_BUILD_FAILURE_CHARS": FEEDBACK_BUILD_FAILURE_CHARS,
    "FEEDBACK_FINDING_DETAIL_CHARS": FEEDBACK_FINDING_DETAIL_CHARS,
    "FEEDBACK_FINDING_FIX_CHARS": FEEDBACK_FINDING_FIX_CHARS,
    "FEEDBACK_REAL_ENTRY_CHARS": FEEDBACK_REAL_ENTRY_CHARS,
    "FEEDBACK_TOTAL_REJECTION_CHARS": FEEDBACK_TOTAL_REJECTION_CHARS,
    "QA_FINAL_CHECKLIST_JSON_CHARS": QA_FINAL_CHECKLIST_JSON_CHARS,
    "QA_FINAL_CHECKLIST_FINDINGS_ITEMS": QA_FINAL_CHECKLIST_FINDINGS_ITEMS,
    "QA_FINAL_CHECKLIST_REASON_CHARS": QA_FINAL_CHECKLIST_REASON_CHARS,
    "QA_FINAL_CHECKLIST_DETAIL_CHARS": QA_FINAL_CHECKLIST_DETAIL_CHARS,
    "QA_FINAL_CHECKLIST_FIX_CHARS": QA_FINAL_CHECKLIST_FIX_CHARS,
    "QA_FINAL_CHECKLIST_PATH_CHARS": QA_FINAL_CHECKLIST_PATH_CHARS,
    "QA_FINAL_CHECKLIST_CATEGORY_CHARS": QA_FINAL_CHECKLIST_CATEGORY_CHARS,
    "QA_REJECT_REASON_CHARS": QA_REJECT_REASON_CHARS,
    "REWORK_PROPOSAL_REASON_CHARS": REWORK_PROPOSAL_REASON_CHARS,
    "GROUP_REVIEW_REASON_CHARS": GROUP_REVIEW_REASON_CHARS,
    "DISPOSITION_GUIDANCE_CHARS": DISPOSITION_GUIDANCE_CHARS,
    "OVERRIDE_MODEL_CHARS": OVERRIDE_MODEL_CHARS,
    "AI_REVIEW_NOTE_CHARS": AI_REVIEW_NOTE_CHARS,
    "L1_FAILURE_FEEDBACK_CHARS": L1_FAILURE_FEEDBACK_CHARS,
    "REPAIR_AUDIT_DETAIL_CHARS": REPAIR_AUDIT_DETAIL_CHARS,
    "CONTRACT_CHECK_DETAIL_CHARS": CONTRACT_CHECK_DETAIL_CHARS,
    "CONTRACT_CHECK_EVIDENCE_CHARS": CONTRACT_CHECK_EVIDENCE_CHARS,
    "SCENARIO_REPLAY_LOG_CHARS": SCENARIO_REPLAY_LOG_CHARS,
    "FAILURE_FINGERPRINT_TEXT_CHARS": FAILURE_FINGERPRINT_TEXT_CHARS,
    "QA_FINAL_PROJECTION_FINDINGS_ITEMS": QA_FINAL_PROJECTION_FINDINGS_ITEMS,
    "QA_FINAL_PROJECTION_NOTES_ITEMS": QA_FINAL_PROJECTION_NOTES_ITEMS,
    "QA_FINAL_PROJECTION_NOTE_CHARS": QA_FINAL_PROJECTION_NOTE_CHARS,
    "QA_FINAL_PROJECTION_SUMMARY_CHARS": QA_FINAL_PROJECTION_SUMMARY_CHARS,
    "QA_FINAL_RAW_DETAIL_CHARS": QA_FINAL_RAW_DETAIL_CHARS,
    "UI_REJECT_REASON_CHARS": UI_REJECT_REASON_CHARS,
    "UI_REJECT_REASON_FINDINGS_ITEMS": UI_REJECT_REASON_FINDINGS_ITEMS,
    "UI_REJECT_FINDING_CHARS": UI_REJECT_FINDING_CHARS,
    "UI_TOTAL_REJECTION_SUMMARY_CHARS": UI_TOTAL_REJECTION_SUMMARY_CHARS,
    "UI_TOTAL_REJECTION_FINDINGS_ITEMS": UI_TOTAL_REJECTION_FINDINGS_ITEMS,
    "STUDIO_QA_FINDINGS_ITEMS": STUDIO_QA_FINDINGS_ITEMS,
    "STUDIO_QA_FINDING_CHARS": STUDIO_QA_FINDING_CHARS,
    "STUDIO_QA_FIX_CHARS": STUDIO_QA_FIX_CHARS,
    "REASONING_GUARD_STREAM_CHARS": REASONING_GUARD_STREAM_CHARS,
    "REASONING_GUARD_DEFAULT_CHARS": REASONING_GUARD_DEFAULT_CHARS,
    "REASONING_GUARD_L3_MIN_CHARS": REASONING_GUARD_L3_MIN_CHARS,
    "REASONING_GUARD_L3_MAX_CHARS": REASONING_GUARD_L3_MAX_CHARS,
    "REASONING_GUARD_CHARS_PER_TOKEN": REASONING_GUARD_CHARS_PER_TOKEN,
    "MODEL_MAX_TOKENS_DEFAULT": MODEL_MAX_TOKENS_DEFAULT,
    "MODEL_MAX_TOKENS_COMPLEX": MODEL_MAX_TOKENS_COMPLEX,
    "L2_QA_MAX_TOKENS_DEFAULT": L2_QA_MAX_TOKENS_DEFAULT,
    "L2_QA_MAX_TOKENS_HARD_CAP": L2_QA_MAX_TOKENS_HARD_CAP,
    "TEST_GATE_FAILURE_OUTPUT_CHARS": TEST_GATE_FAILURE_OUTPUT_CHARS,
    "MAX_BROWSER_CASE_STEPS": MAX_BROWSER_CASE_STEPS,
    "MAX_BROWSER_STEP_REPEAT": MAX_BROWSER_STEP_REPEAT,
    "MAX_BROWSER_STEP_WAIT_MS": MAX_BROWSER_STEP_WAIT_MS,
    "DEFAULT_BROWSER_REPEAT_WAIT_MS": DEFAULT_BROWSER_REPEAT_WAIT_MS,
    "MAX_BROWSER_CASE_TIMEOUT_SEC": MAX_BROWSER_CASE_TIMEOUT_SEC,
    "MODEL_FAILOVER_COOLDOWN_SEC": MODEL_FAILOVER_COOLDOWN_SEC,
    "MODEL_FAILOVER_COOLDOWN_MAX_ENTRIES": MODEL_FAILOVER_COOLDOWN_MAX_ENTRIES,
    "MAX_AUTO_AUTHORIZATION_RENEWALS": MAX_AUTO_AUTHORIZATION_RENEWALS,
    "VISUAL_CONTRACT_CONTEXT_CHARS": VISUAL_CONTRACT_CONTEXT_CHARS,
    "VISUAL_THEME_RATIONALE_CHARS": VISUAL_THEME_RATIONALE_CHARS,
    "ART_GLOBAL_CONSTRAINTS_SUMMARY_CHARS": ART_GLOBAL_CONSTRAINTS_SUMMARY_CHARS,
    "ART_GLOBAL_CONSTRAINTS_VALUE_CHARS": ART_GLOBAL_CONSTRAINTS_VALUE_CHARS,
    "ART_MANIFEST_COMPACT_MAX_ENTRIES": ART_MANIFEST_COMPACT_MAX_ENTRIES,
    "ART_MANIFEST_COMPACT_CHARS": ART_MANIFEST_COMPACT_CHARS,
    "ART_MANIFEST_BINDS_CHARS": ART_MANIFEST_BINDS_CHARS,
    "ART_MANIFEST_FIELD_CHARS": ART_MANIFEST_FIELD_CHARS,
    "HTML5_DRAWN_ASSETS_TELEMETRY_MAX": HTML5_DRAWN_ASSETS_TELEMETRY_MAX,
    "VISUAL_CONTRAST_NORMAL_TEXT_MIN_PERMILLE": VISUAL_CONTRAST_NORMAL_TEXT_MIN_PERMILLE,
    "VISUAL_CONTRAST_LARGE_TEXT_MIN_PERMILLE": VISUAL_CONTRAST_LARGE_TEXT_MIN_PERMILLE,
    "VISUAL_CONTRAST_UI_CONTROL_MIN_PERMILLE": VISUAL_CONTRAST_UI_CONTROL_MIN_PERMILLE,
    "VISUAL_PALETTE_ADJUST_ITERATIONS": VISUAL_PALETTE_ADJUST_ITERATIONS,
    "VISUAL_CAPTURE_VIEWPORT_WIDTH": VISUAL_CAPTURE_VIEWPORT_WIDTH,
    "VISUAL_CAPTURE_VIEWPORT_HEIGHT": VISUAL_CAPTURE_VIEWPORT_HEIGHT,
    "VISUAL_CAPTURE_TIMEOUT_SEC_DEFAULT": VISUAL_CAPTURE_TIMEOUT_SEC_DEFAULT,
    "VISUAL_CAPTURE_SETTLE_WAIT_MS": VISUAL_CAPTURE_SETTLE_WAIT_MS,
    "VISUAL_CAPTURE_STEP_WAIT_MS": VISUAL_CAPTURE_STEP_WAIT_MS,
    "VISUAL_CAPTURE_SHORT_WAIT_MS": VISUAL_CAPTURE_SHORT_WAIT_MS,
    "VISUAL_CAPTURE_FEEDBACK_WAIT_MS": VISUAL_CAPTURE_FEEDBACK_WAIT_MS,
    "VISUAL_CAPTURE_MAX_INTERACTION_STEPS": VISUAL_CAPTURE_MAX_INTERACTION_STEPS,
    "VISUAL_CAPTURE_MAX_FRAMES": VISUAL_CAPTURE_MAX_FRAMES,
    "VISUAL_DRAWIMAGE_PROBE_MAX": VISUAL_DRAWIMAGE_PROBE_MAX,
    "VISUAL_CAPTURE_TEXT_CHARS": VISUAL_CAPTURE_TEXT_CHARS,
    "VISUAL_CAPTURE_DOM_MAX_TEXTS": VISUAL_CAPTURE_DOM_MAX_TEXTS,
    "VISUAL_CAPTURE_DOM_MAX_CONTROLS": VISUAL_CAPTURE_DOM_MAX_CONTROLS,
    "VISUAL_CAPTURE_DOM_MAX_BACKGROUNDS": VISUAL_CAPTURE_DOM_MAX_BACKGROUNDS,
    "VISUAL_NON_BLANK_MIN_RATIO_PERMILLE": VISUAL_NON_BLANK_MIN_RATIO_PERMILLE,
    "VISUAL_NON_BLANK_MAX_RATIO_PERMILLE": VISUAL_NON_BLANK_MAX_RATIO_PERMILLE,
    "VISUAL_NON_BLANK_COLOR_TOLERANCE": VISUAL_NON_BLANK_COLOR_TOLERANCE,
    "VISUAL_ASPECT_MAX_DISTORTION_PERMILLE": VISUAL_ASPECT_MAX_DISTORTION_PERMILLE,
    "VISUAL_DRAWN_MIN_PX": VISUAL_DRAWN_MIN_PX,
    "VISUAL_STATE_DIFF_MIN_RATIO_PERMILLE": VISUAL_STATE_DIFF_MIN_RATIO_PERMILLE,
    "VISUAL_STATE_DIFF_TOLERANCE": VISUAL_STATE_DIFF_TOLERANCE,
    "VISUAL_PALETTE_UNEXPECTED_AREA_RATIO_PERMILLE": VISUAL_PALETTE_UNEXPECTED_AREA_RATIO_PERMILLE,
    "VISUAL_PALETTE_CHROME_MIN_WIDTH_RATIO_PERMILLE": VISUAL_PALETTE_CHROME_MIN_WIDTH_RATIO_PERMILLE,
    "VISUAL_PALETTE_CHROME_MAX_Y_RATIO_PERMILLE": VISUAL_PALETTE_CHROME_MAX_Y_RATIO_PERMILLE,
    "VISUAL_PALETTE_CHROME_MIN_HEIGHT_PX": VISUAL_PALETTE_CHROME_MIN_HEIGHT_PX,
    "VISUAL_PALETTE_DARK_LUMINANCE_MAX_PERMILLE": VISUAL_PALETTE_DARK_LUMINANCE_MAX_PERMILLE,
    "VISUAL_PALETTE_LIGHT_LUMINANCE_MIN_PERMILLE": VISUAL_PALETTE_LIGHT_LUMINANCE_MIN_PERMILLE,
    "VISUAL_LARGE_TEXT_MIN_PX": VISUAL_LARGE_TEXT_MIN_PX,
    "VISUAL_LARGE_TEXT_BOLD_MIN_PX": VISUAL_LARGE_TEXT_BOLD_MIN_PX,
    "VISUAL_CLIP_OVERFLOW_TOLERANCE_PX": VISUAL_CLIP_OVERFLOW_TOLERANCE_PX,
    "VISUAL_QA_REPORT_MAX_FRAMES": VISUAL_QA_REPORT_MAX_FRAMES,
    "VISUAL_VLM_MAX_FRAMES": VISUAL_VLM_MAX_FRAMES,
    "VISUAL_VLM_IMAGE_MAX_EDGE_PX": VISUAL_VLM_IMAGE_MAX_EDGE_PX,
    "VISUAL_VLM_MAX_TOTAL_BYTES": VISUAL_VLM_MAX_TOTAL_BYTES,
    "VISUAL_VLM_MAX_SINGLE_IMAGE_BYTES": VISUAL_VLM_MAX_SINGLE_IMAGE_BYTES,
    "VISUAL_VLM_MAX_POLISH_ROUNDS": VISUAL_VLM_MAX_POLISH_ROUNDS,
    "VISUAL_VLM_HARD_MAX_ROUNDS": VISUAL_VLM_HARD_MAX_ROUNDS,
    "VISUAL_VLM_MIN_SCORE_GAIN_MILLIS": VISUAL_VLM_MIN_SCORE_GAIN_MILLIS,
    "VISUAL_VLM_TEMPERATURE_MILLIS": VISUAL_VLM_TEMPERATURE_MILLIS,
    "VISUAL_VLM_TIMEOUT_SEC": VISUAL_VLM_TIMEOUT_SEC,
    "VISUAL_VLM_MAX_TOKENS": VISUAL_VLM_MAX_TOKENS,
    "VISUAL_VLM_PROBE_TIMEOUT_SEC": VISUAL_VLM_PROBE_TIMEOUT_SEC,
    "VISUAL_VLM_MAX_DEFECTS": VISUAL_VLM_MAX_DEFECTS,
    "VISUAL_VLM_TEXT_FIELD_CHARS": VISUAL_VLM_TEXT_FIELD_CHARS,
    "VISUAL_VLM_SUMMARY_CHARS": VISUAL_VLM_SUMMARY_CHARS,
    "VISUAL_VLM_HISTORY_SCAN_LIMIT": VISUAL_VLM_HISTORY_SCAN_LIMIT,
}


def get_limit(name: str) -> int:
    """按信息流名称查询上限值；未登记名称显式抛 ``KeyError``（fail-closed）。"""
    key = str(name or "").strip()
    if key not in LIMITS:
        raise KeyError(f"未登记的 limits 名称: {name!r}")
    return LIMITS[key]


def maybe_limit(name: str, default: Optional[int] = None) -> Optional[int]:
    """按名称查询上限；未登记时返回 ``default``（不抛异常）。"""
    return LIMITS.get(str(name or "").strip(), default)


def limits_snapshot() -> Dict[str, int]:
    """返回注册表副本，供审计/快照/前端导出使用。"""
    return dict(LIMITS)


def limit_names() -> Tuple[str, ...]:
    """返回已登记的信息流名称（排序后）。"""
    return tuple(sorted(LIMITS))


def clip_head_tail(
    text: Any,
    limit: int,
    marker: str = "…",
    *,
    head_ratio: float = 0.5,
) -> str:
    """统一头尾保留裁剪：保留头段 + 标记 + 尾段，总长度不超过 ``limit``。

    - ``len(text) <= limit`` 时原样返回；
    - ``head_ratio`` 控制头段占比（默认 0.5；错误输出可用 1/3 保留更多尾部断言）；
    - 标记 ``marker`` 计入总长度；``marker=""`` 时不插入标记（仍保持头尾保留）；
    - ``limit <= 0`` 返回空串。
    """
    if text is None:
        return ""
    value = str(text)
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        return ""
    if cap <= 0:
        return ""
    if len(value) <= cap:
        return value
    marker_text = "…" if marker is None else str(marker)
    if len(marker_text) >= cap:
        return (marker_text or value)[:cap]
    budget = cap - len(marker_text)
    try:
        ratio = float(head_ratio)
    except (TypeError, ValueError):
        ratio = 0.5
    ratio = max(0.0, min(1.0, ratio))
    head_len = min(budget, max(0, int(budget * ratio)))
    tail_len = budget - head_len
    head = value[:head_len] if head_len > 0 else ""
    tail = value[-tail_len:] if tail_len > 0 else ""
    return head + marker_text + tail


def clip_to_flow(
    text: Any,
    flow_name: str,
    marker: str = "…",
    *,
    head_ratio: float = 0.5,
) -> str:
    """按注册表中已登记的信息流名称裁剪文本（查不到名称时抛 ``KeyError``）。"""
    return clip_head_tail(text, get_limit(flow_name), marker, head_ratio=head_ratio)


__all__ = [
    "DEFAULT_BROWSER_REPEAT_WAIT_MS",
    "FAILURE_FINGERPRINT_TEXT_CHARS",
    "FEEDBACK_BUILD_FAILURE_CHARS",
    "FEEDBACK_DEFAULT_CHARS",
    "FEEDBACK_FINDING_DETAIL_CHARS",
    "FEEDBACK_FINDING_FIX_CHARS",
    "FEEDBACK_REAL_ENTRY_CHARS",
    "FEEDBACK_TOTAL_REJECTION_CHARS",
    "INTEG_REWORK_DIFF_CHAR_BUDGET",
    "INTEG_REWORK_FULL_FILES_CHAR_BUDGET",
    "INTEG_REF_PER_FILE_CHARS",
    "INTEG_REF_TOTAL_CHARS",
    "L2_QA_KEY_ENTRY_EXCERPT_CHARS",
    "L2_QA_EXCERPT_TOTAL_CHARS",
    "L2_QA_RUNTIME_ENTRY_READ_CHARS",
    "L2_QA_FINAL_EXCERPT_TOTAL_CHARS",
    "L2_QA_FINAL_TIER1_RESERVE_CHARS",
    "L2_QA_SVG_SUMMARY_SNIPPET_CHARS",
    "L2_QA_SVG_MAX_TEXT_LABELS",
    "L2_QA_SVG_MAX_READ_BYTES",
    "L2_QA_MANAGED_FILE_MAX_READ_BYTES",
    "LIMITS",
    "MAX_BROWSER_CASE_STEPS",
    "MAX_BROWSER_CASE_TIMEOUT_SEC",
    "MAX_BROWSER_STEP_REPEAT",
    "MAX_BROWSER_STEP_WAIT_MS",
    "MAX_AUTO_AUTHORIZATION_RENEWALS",
    "MODEL_FAILOVER_COOLDOWN_MAX_ENTRIES",
    "MODEL_FAILOVER_COOLDOWN_SEC",
    "REPAIR_PATCH_TOTAL_CHARS",
    "SMOKE_FAILURE_DETAIL_CHARS",
    "SMOKE_TEST_OUTPUT_CHARS",
    "VISUAL_CONTRACT_CONTEXT_CHARS",
    "VISUAL_THEME_RATIONALE_CHARS",
    "ART_GLOBAL_CONSTRAINTS_SUMMARY_CHARS",
    "ART_GLOBAL_CONSTRAINTS_VALUE_CHARS",
    "ART_MANIFEST_COMPACT_MAX_ENTRIES",
    "ART_MANIFEST_COMPACT_CHARS",
    "ART_MANIFEST_BINDS_CHARS",
    "ART_MANIFEST_FIELD_CHARS",
    "HTML5_DRAWN_ASSETS_TELEMETRY_MAX",
    "VISUAL_CONTRAST_NORMAL_TEXT_MIN_PERMILLE",
    "VISUAL_CONTRAST_LARGE_TEXT_MIN_PERMILLE",
    "VISUAL_CONTRAST_UI_CONTROL_MIN_PERMILLE",
    "VISUAL_PALETTE_ADJUST_ITERATIONS",
    "VISUAL_CAPTURE_VIEWPORT_WIDTH",
    "VISUAL_CAPTURE_VIEWPORT_HEIGHT",
    "VISUAL_CAPTURE_TIMEOUT_SEC_DEFAULT",
    "VISUAL_CAPTURE_SETTLE_WAIT_MS",
    "VISUAL_CAPTURE_STEP_WAIT_MS",
    "VISUAL_CAPTURE_SHORT_WAIT_MS",
    "VISUAL_CAPTURE_FEEDBACK_WAIT_MS",
    "VISUAL_CAPTURE_MAX_INTERACTION_STEPS",
    "VISUAL_CAPTURE_MAX_FRAMES",
    "VISUAL_DRAWIMAGE_PROBE_MAX",
    "VISUAL_CAPTURE_TEXT_CHARS",
    "VISUAL_CAPTURE_DOM_MAX_TEXTS",
    "VISUAL_CAPTURE_DOM_MAX_CONTROLS",
    "VISUAL_CAPTURE_DOM_MAX_BACKGROUNDS",
    "VISUAL_NON_BLANK_MIN_RATIO_PERMILLE",
    "VISUAL_NON_BLANK_MAX_RATIO_PERMILLE",
    "VISUAL_NON_BLANK_COLOR_TOLERANCE",
    "VISUAL_ASPECT_MAX_DISTORTION_PERMILLE",
    "VISUAL_DRAWN_MIN_PX",
    "VISUAL_STATE_DIFF_MIN_RATIO_PERMILLE",
    "VISUAL_STATE_DIFF_TOLERANCE",
    "VISUAL_PALETTE_UNEXPECTED_AREA_RATIO_PERMILLE",
    "VISUAL_PALETTE_CHROME_MIN_WIDTH_RATIO_PERMILLE",
    "VISUAL_PALETTE_CHROME_MAX_Y_RATIO_PERMILLE",
    "VISUAL_PALETTE_CHROME_MIN_HEIGHT_PX",
    "VISUAL_PALETTE_DARK_LUMINANCE_MAX_PERMILLE",
    "VISUAL_PALETTE_LIGHT_LUMINANCE_MIN_PERMILLE",
    "VISUAL_LARGE_TEXT_MIN_PX",
    "VISUAL_LARGE_TEXT_BOLD_MIN_PX",
    "VISUAL_CLIP_OVERFLOW_TOLERANCE_PX",
    "VISUAL_QA_REPORT_MAX_FRAMES",
    "VISUAL_VLM_MAX_FRAMES",
    "VISUAL_VLM_IMAGE_MAX_EDGE_PX",
    "VISUAL_VLM_MAX_TOTAL_BYTES",
    "VISUAL_VLM_MAX_SINGLE_IMAGE_BYTES",
    "VISUAL_VLM_MAX_POLISH_ROUNDS",
    "VISUAL_VLM_HARD_MAX_ROUNDS",
    "VISUAL_VLM_MIN_SCORE_GAIN_MILLIS",
    "VISUAL_VLM_TEMPERATURE_MILLIS",
    "VISUAL_VLM_TIMEOUT_SEC",
    "VISUAL_VLM_MAX_TOKENS",
    "VISUAL_VLM_PROBE_TIMEOUT_SEC",
    "VISUAL_VLM_MAX_DEFECTS",
    "VISUAL_VLM_TEXT_FIELD_CHARS",
    "VISUAL_VLM_SUMMARY_CHARS",
    "VISUAL_VLM_HISTORY_SCAN_LIMIT",
    "clip_head_tail",
    "clip_to_flow",
    "get_limit",
    "limit_names",
    "limits_snapshot",
    "maybe_limit",
]

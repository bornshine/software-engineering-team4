"""正式运行时联调（INTEG-RUNTIME）的共享契约常量。

L3 已经在 ``execution_plane/integ_runtime.py`` 中定义并运行 ``INTEG-RUNTIME``
任务与 ``TG-INTEG-RUNTIME`` 组；L2 过去没有这两个对象，导致 E1 计划与 L3
计划组集合不一致、TG-INTEG-RUNTIME 永远不被 L2 派发/验收。本模块把 L2 与
L3 必须逐字段一致的契约放在一起，L2 直接消费；L3 的既有定义保持不变，
由 ``tests/test_v67_l2_l3_joint_virtual.py`` 的契约一致性用例做逐字段校验，
并由同文件的真实 HTTP 联合虚拟流程验证 TG-INTEG-RUNTIME 的跨层派发/验收，防止漂移。

这里只放共享常量与纯构造器，不引入任何 execution_plane 依赖。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from se_contracts.entry_contract import HTML_REPEAT_TO_TERMINAL_REQUIREMENT
from se_contracts.schemas import TaskKind, TaskRecord

GROUP_ID = "TG-INTEG-RUNTIME"
TASK_ID = "INTEG-RUNTIME"
CHECKPOINT = f"{GROUP_ID}-M1"
TITLE = "运行时联调：系统声明与生成索引接入入口"

#: INTEG-RUNTIME-AC4（HTML5 / Godot 双引擎通用口径，单一权威文本）。
#: 检查对象仅限本组写域内交付/修改的运行时代码、场景与测试文件；上游只读
#: 已合入文件与 JSON 元数据说明字段（note/comment/description 等非运行时
#: 渲染文本）不得仅凭说明用途/禁止事项中的“占位”字眼机械判为未实现占位符。
INTEG_RUNTIME_AC4_TEXT = (
    "无骨架残留（检查对象仅限本组写域内交付/修改的运行时代码、场景与测试"
    "文件）：上述文件不得含未实现占位符/骨架残留/SKELETON/placeholder/"
    "TODO/FIXME/演示假数据或向玩家展示的占位文案，TECH 占位接线被真实"
    "联调逻辑替换；上游只读已合入文件以及 JSON 元数据说明字段（如 note/"
    "comment/description 中用于解释用途或禁止事项、注明“非台词、禁用于"
    "界面”等非运行时渲染文本）不属于未实现占位符，不得仅凭其中“占位”"
    "等字眼机械判 FAIL；真正骨架残留或运行时未实现占位仍须拒绝。"
)

#: 与 execution_plane.integ_runtime.WRITE_SCOPE 逐项一致（通用 2D 运行时入口与
#: 写域目录；具体模块目录可由 runtime_write_scope 按项目 GDD 收窄）。
WRITE_SCOPE: List[str] = [
    "game/src/main.js",
    "game/index.html",
    "game/styles.css",
    "game/src/modules/",
    "game/tests/integration/",
]

#: 通用 2D 联调生产质量硬要求（HTML5 / Godot 均适用，零项目特判）。
GENERIC_2D_QUALITY_RULES = (
    "【通用 2D 联调质量硬要求（HTML5 / Godot 均适用，必须全部满足）】"
    "1) 独立视觉图层防遮挡与退出态清层：背景、主视觉/指示器、动效/残影、状态特效覆盖层、结算徽标必须使用独立节点或独立图层，"
    "严禁将全部非背景资产混写进同一覆盖层精灵或按宽泛路径子串匹配误覆写主视觉节点；"
    "退出瞬态、危险态、结算态时必须显式隐藏或清空对应覆盖层，确保特效与结果文案不遮挡核心判定/读数区。"
    "2) 待机提示与输入设备模式一致：待机提示文案仅在待机阶段显示，进入玩法阶段立即清空且不与叙事标签重复；"
    "键盘与触屏/鼠标输入必须在事件入口实时维护设备模式状态，按当前设备差异渲染按钮与提示文案。"
    "3) 音频模块真实接入与多声道门控：若项目已交付独立音频反馈系统模块（如 src/systems/ 下的音频模块），主入口必须真实加载接入而不得漏接；"
    "循环音须拆分背景/持续操作/警报独立声道，并受音频解锁门控、静音开关与玩法阶段约束；"
    "重开或静音时必须立即调用一次性音效播放器的 stop() 截断残余尾音。"
    "4) 主循环帧步进与原始按键边沿解耦：持续时间推进、固定视觉抽帧节拍与原始按下/松手/短按边沿事件必须解耦，"
    "严禁在每次原始按下或松手时重复整秒扣减倒计时，严禁在空闲帧伪造松手事件；视觉抽帧须随节拍真实推进，快速连点不得异常加速倒计时。"
    "5) 生成索引 binds 兼容：消费 game/src/generated/*_index.json 时必须同时兼容字典型与数组型 binds 以及 variant 条件表达。"
)

#: 通用 2D 联调单组审校清单（AI.REVIEW.v1，HTML5 / Godot 均适用）。
GENERIC_2D_QUALITY_REVIEW = (
    "【通用 2D 联调质量审校清单（HTML5 / Godot 均适用，逐项核对，任一缺失判 FAIL）】"
    "1) 独立视觉图层与退出态清层：背景、主视觉/指示器、动效/残影、状态特效覆盖层、结算徽标是否各用独立节点/图层，"
    "有无把全部非背景资产混写进同一覆盖层精灵或按宽泛路径子串匹配误覆写主视觉节点；"
    "退出瞬态、危险态、结算态时是否显式隐藏或清空对应覆盖层，特效与结果词是否遮挡核心判定/读数区。"
    "2) 待机提示与输入设备模式：待机提示文案是否仅在待机阶段显示、进入玩法阶段立即清空且不与叙事标签重复；"
    "键盘与触屏/鼠标输入是否在事件入口实时维护设备模式状态并按当前设备差异渲染按钮与提示文案。"
    "3) 音频模块真实接入与多声道门控：若已交付独立音频反馈系统模块（如 src/systems/ 下的音频模块），主入口是否真实加载接入；"
    "循环音是否拆分背景/持续操作/警报独立声道并受音频解锁门控、静音开关与玩法阶段约束；"
    "重开或静音时是否立即调用一次性音效播放器 stop() 截断残余尾音。"
    "4) 主循环帧步进与按键边沿解耦：持续时间推进、固定视觉抽帧节拍与原始按下/松手/短按边沿是否解耦，"
    "有无在每次原始按下或松手时重复整秒扣减倒计时或在空闲帧伪造松手事件；视觉抽帧是否随节拍真实推进、快速连点是否异常加速倒计时。"
    "5) 生成索引 binds 兼容：消费 game/src/generated/*_index.json 时是否同时兼容字典型与数组型 binds 以及 variant 条件表达。"
)

#: 通用 2D 质量要求在 guidance 中的精简摘要。
GENERIC_2D_QUALITY_GUIDANCE = (
    "并逐条满足通用 2D 联调质量硬要求：独立视觉图层分离与退出态清层（含退出瞬态）；待机提示与输入设备模式一致；"
    "音频模块真实接入与多声道门控（重开/静音 stop() 截断尾音）；主循环帧步进与原始按键边沿解耦（含倒计时与空闲帧）；"
    "生成索引同时兼容字典型与数组型 binds 及 variant 条件表达。"
)

#: 通用 2D 质量要求在验收条款中的精简摘要。
GENERIC_2D_QUALITY_AC_SUMMARY = (
    "通用 2D 质量硬要求（HTML5 / Godot 均适用）：独立视觉图层分离与退出态清层（含退出瞬态）；"
    "待机提示与输入设备模式一致；音频模块真实接入与多声道门控（重开/静音 stop() 截断尾音）；"
    "主循环帧步进与原始按键边沿解耦（含倒计时与空闲帧）；生成索引同时兼容字典型与数组型 binds 及 variant。"
)

#: HTML5 实时与真实媒体/7 项浏览器可玩硬门的前置要求（单一权威文本，
#: html5-web 与 web-canvas-ts 插件、INTEG AC 与生产提示共用，禁止各写一份）。
RUNTIME_MEDIA_GUIDANCE = (
    "HTML5 实时与真实媒体硬要求："
    "（a）单一权威状态源：严禁在 main.js 保留脱离系统的空壳 RuntimeKernel，"
    "所有 DOM/画布渲染必须读同一份由输入与 tick 更新的权威状态；"
    "（b）先 canonInput 再路由：系统声明 inputs 与玩家输入都先经 canonInput "
    "归一化再做过滤匹配，防止前缀不一致漏派发；"
    "（c）真实 SVG 绘制与真实 WAV 播放：必须通过 Image/drawImage（new Image + "
    "ctx.drawImage，或 `import { createMediaAssetBank, createPlayableGameHost } "
    "from \"./platform/html5_media_runtime.mjs\"`）加载绘制真实 SVG 并通过 "
    "AudioContext/<audio>（或 html5_media_runtime.mjs）解码播放真实 WAV，"
    "严禁仅写 canvas.dataset.activeArt / canvas.dataset.activeAudio 假装已接媒体；"
    "（d）实时主循环：浏览器动画、倒计时与节拍游标由 requestAnimationFrame "
    "delta time（dtMs 传入 stepFrame/tickHooks）驱动，离线测试传显式 dtMs 保持确定性；"
    "（e）真实浏览器 7 项可玩硬门前置要求：所有交互控件（controls_in_viewport，"
    "data-testid=\"game-start\" 与 [data-input-id] 按钮）必须完整落入 1280x720 视口内（用 CSS 约束布局，"
    "如 #game-canvas { max-height: calc(100vh - 220px); }，不可只靠滚动才能点到）；"
    "真实 SVG/图片须经 Image/ctx.drawImage 实际绘制并更新 "
    "window.__SE_RUNTIME_TELEMETRY__ 的 loadedSvgCount/renderedSvgCount；"
    "真实音频须经 AudioContext 解码播放或 <audio> 元素真实加载/播放并更新 "
    "audioLoadedCount/audioDecodedCount/audioPlayedCount（可直接复用 "
    "game/src/platform/html5_media_runtime.mjs）；"
    "渲染遥测钩子 window.__SE_RUNTIME_TELEMETRY__ 必须真实累加，禁止伪造计数。"
)

#: 入口初始状态口径与 SYS 声明合并优先级（TECH / INTEG / 发布门共用）。
ENTRY_INITIAL_STATE_CONTRACT = (
    "入口初始状态口径：初始 data-game-state（HTML）/se_state（Godot）必须从项目契约派生——"
    "优先取 SYS 声明 *_system.json 的 initial_state，其次 handoff "
    "contracts/state_events.json 的 phase 类状态默认值/枚举首值；映射规则 "
    "READY/IDLE/BOOT→ready、PLAYING/ACTIVE→playing、PAUSED→paused、WON→won、"
    "LOST/LOSE→lost；无任何声明时默认 playing。"
    "状态初始化合并优先级：以 *_system.json 声明 initial_state 为准，"
    "脚手架/契约注册表默认值不得覆盖 SYS 声明初值（先 cloneInitialState()/契约默认，"
    "再展开 SYS initial_state 并据此重算 entryState）。"
)

#: HTML main.js 导出约定（与 game/tests/replay.test.mjs 兼容，不因薄入口误杀）。
HTML_MAIN_EXPORT_CONTRACT = (
    "main.js 导出约定（兼容 game/tests/replay.test.mjs）：可导出 createGameHost"
    "（须同时导出 mountHost；无参 createGameHost().store.state.entryState 必须等于"
    "派生入口初值，stepFrame(16).tick===1），或导出 createRuntimeCore/startGame/default "
    "之一；薄入口（仅 DOM 装配、无上述导出）只要无 DOM import 不抛错同样兼容；"
    "禁止为迎合测试硬写状态或修改测试断言。"
)

#: 7 项真实浏览器可玩硬门在 AC 中的精简要求（HTML 族）。
HTML_PLAYABILITY_PROBE_CONTRACT = (
    "真实浏览器可玩硬门前置要求（7 项 probe 全部通过）：所有可见交互控件"
    "（game-start 与 [data-input-id] 按钮）须完整落入 1280x720 视口内"
    "（CSS 约束布局，如 canvas max-height: calc(100vh - 220px)）；"
    "真实 SVG/图片必须经 Image/ctx.drawImage 实际绘制并更新 "
    "渲染遥测钩子 window.__SE_RUNTIME_TELEMETRY__.loadedSvgCount/renderedSvgCount；"
    "真实音频必须经 AudioContext 解码播放或 <audio> 真实加载/播放并更新 "
    "audioLoadedCount/audioDecodedCount/audioPlayedCount，可直接复用 "
    "game/src/platform/html5_media_runtime.mjs。"
    + HTML_REPEAT_TO_TERMINAL_REQUIREMENT
)

#: SYS 任务 build_output_contract 专属声明编写规则键；INTEG-RUNTIME 禁写
#: *_system.json，enrich_context 必须清除这些残留规则。
_SYS_DECLARATION_CONTRACT_KEYS = (
    "initial_state_rule",
    "transitions_rule",
    "frame_policy_rule",
    "contract_grounding_rule",
    "contract_id_array_rule",
    "scenario_vocabulary",
    "symbol_rule",
)

GODOT_WRITE_SCOPE: List[str] = [
    "game/project.godot",
    "game/scenes/",
    "game/scripts/",
    "game/src/main.gd",
    "game/tests/integration/",
]

REQUIRED_TEST_FILES: List[str] = [
    "game/tests/integration/runtime_integration.test.mjs",
    "game/tests/integration/main_dom_smoke.test.mjs",
]

GODOT_REQUIRED_TEST_FILES: List[str] = [
    "game/tests/integration/runtime_integration.gd",
]

REQUIRED_FILES: List[str] = [
    "game/src/main.js", "game/index.html", *REQUIRED_TEST_FILES,
]

GODOT_REQUIRED_FILES: List[str] = [
    "game/project.godot",
    "game/scenes/main.tscn",
    "game/src/main.gd",
    *GODOT_REQUIRED_TEST_FILES,
]

FORBIDDEN_PATHS: List[str] = [
    "game/src/systems/",
    "game/src/generated/",
    "game/src/platform/",
    "game/tools/",
    "game/styles/theme_tokens.css",
    "game/contracts/",
    "contracts/",
    "game/package.json",
    "game/data/",
    "game/assets/",
]

#: 统一视觉风格契约在 INTEG-RUNTIME 生产/审校侧的单一权威口径
#: （HTML5 / Godot 共用，零项目特判）。
VISUAL_CONTRACT_RUNTIME_GUIDANCE = (
    "遵守上下文 visual_style_contract（render_mode / palette_tokens / layout_spec / "
    "asset_role_rules / motion_feedback）：HTML 族在 game/styles.css 消费 "
    "game/styles/theme_tokens.css 的 --se-* CSS 变量并保持回退对比度可读；"
    "Godot 消费 game/resources/theme_tokens.gd 常量；"
    "严禁在 background 层全屏拉伸非背景/瞬态精灵；"
    "禁止向玩家裸露原始引擎代号或 ST_/EVT_/IN_ 等内部标识符；"
    "按 art_manifest_compact 中每件资产的 role/layer/lifecycle 与 binds/when 正确绑定绘制，"
    "瞬态特效不得常驻。"
)

VISUAL_CONTRACT_RUNTIME_RULES = (
    "【视觉风格契约硬要求（visual_style_contract/v1）】"
    "1) 严格读取上下文 visual_style_contract：按 render_mode 选择渲染路线（procedural_vector / "
    "raster_sprite / hybrid），色板只用 palette_tokens，布局遵循 layout_spec 安全区与 chrome_mode；"
    "2) HTML 族页面在 game/styles.css 消费 game/styles/theme_tokens.css 定义的 --se-page-bg / "
    "--se-stage-bg / --se-surface-card / --se-surface-border / --se-ink-primary / --se-ink-muted / "
    "--se-accent-primary 等 CSS 变量，禁止硬编码与主题冲突的深黑条配深色字，禁止在 index.html 用"
    "局部内联样式覆盖主题变量；game/styles/theme_tokens.css 为平台受管只读文件，禁止改写；"
    "Godot 消费 game/resources/theme_tokens.gd 主题常量；"
    "3) 按 art_manifest_compact 的 role/layer/lifecycle 与 binds/when 通用绑定绘制：background 层的"
    "全屏图仅限 role=background 且 fit=cover 的常驻背景，严禁把非背景/瞬态精灵在 background 层全屏"
    "拉伸（优先用 html5_media_runtime.mjs 的 drawManagedAsset 保持原始宽高比，默认 contain）；"
    "瞬态特效（lifecycle=event_transient）只能在对应事件/状态触发时绘制并写遥测 drawnAssets；"
    "4) 若 forbid_raw_engine_tokens_in_visible_ui 为 true，可见 UI 与画布文本严禁裸露原始引擎代号、"
    "ST_/EVT_/IN_ 内部标识符、TODO/undefined/NaN 或纯英文状态码（READY/PLAYING/WON/LOST）。"
)

VISUAL_CONTRACT_RUNTIME_REVIEW = (
    "视觉风格契约审校：是否遵守 visual_style_contract（render_mode/palette_tokens/layout_spec）；"
    "HTML 是否在 game/styles.css 消费 --se-* CSS 变量、未硬编码深黑条配深色字；"
    "是否按 art_manifest_compact 的 role/layer/lifecycle 与 binds/when 绑定，"
    "有无在 background 层全屏拉伸非背景/瞬态精灵；可见 UI 有无裸露原始引擎代号或 ST_/EVT_/IN_ 标识符；"
)

GODOT_FORBIDDEN_PATHS: List[str] = [
    "game/src/systems/",
    "game/src/generated/",
    "game/src/platform/",
    "game/tools/",
    "game/contracts/",
    "contracts/",
    "game/data/",
    "game/assets/",
    "game/addons/",
]

INTEGRATION_TEST_DIR = "game/tests/integration/"
RUNTIME_TEST_FILE = REQUIRED_TEST_FILES[0]

GODOT_FINISH_RULE = (
    "真实入口 finish 别名硬规矩：发布门固定以 se_drive(\"finish\") 驱动、"
    "期望 se_state 由 playing 变为 won，se_drive 必须显式处理 action==\"finish\"。"
    "finish 必须经真实转移序列到达 won：按 SYS 声明 transitions 推导一条合法"
    "输入序列（如 IN_BTN_PRESS 重复推进使张力/进度达到阈值、再 "
    "IN_BTN_RELEASE 命中终局转移），逐个以声明原始 on_input 推进同一共享"
    "状态（有界循环或声明推导的固定序列均可，终局只能由 transitions 的 "
    "set_state 产生）；声明已有 mode=finish 规则时命中该规则推进即可。"
    "禁止 finish 分支直接 se_state=\"won\"、直接写 ST_GAME_STATE=\"won\" 或"
    "跳过 when_state 绕玩法（静态门扫描、审校判 FAIL）；也禁止只认声明输入、"
    "对 finish 无分支——无 finish 处理静态门整包拒绝，处理存在但序列不达 "
    "won 仍由真实入口运行门拒绝。集成测试须断言 se_drive(\"finish\") 后 "
    "se_state==\"won\"（经上述真实序列，非测试内直写状态）。"
)


def engine_family(engine: Any = None) -> str:
    """引擎族：id 含 godot 为 godot，其余（html5-web/web-canvas-ts/未知）为 html。"""
    return "godot" if "godot" in str(engine or "").lower() else "html"


def is_runtime_managed_forbidden(path: Any) -> bool:
    """Return True for platform-managed files that INTEG-RUNTIME may only read.

    These paths may live under an otherwise writable directory (for example
    ``game/src/modules/<gdd>/module_binding.json`` is under ``game/src/modules/``)
    but are owned by the merger/orchestrator and must never be producer artifacts.
    """
    rel = str(path or "").replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    if not rel:
        return False
    if rel == "game/styles/theme_tokens.css":
        return True
    name = rel.rsplit("/", 1)[-1]
    if name == "module_binding.json" or name.endswith("_system.json"):
        return True
    return "/generated/" in f"/{rel}"


def _project_module_dirs(bundle: Any = None, session: Any = None) -> List[str]:
    """Derive ``game/src/modules/<gdd_id>/`` write dirs from the real project."""
    ids: List[str] = []
    gdd_index = getattr(bundle, "gdd_index", None) if bundle is not None else None
    for mod in (getattr(gdd_index, "modules", None) or []):
        gid = str(getattr(mod, "gdd_id", "") or "").strip().lower()
        if gid and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", gid) and ".." not in gid:
            path = f"game/src/modules/{gid}/"
            if path not in ids:
                ids.append(path)
    if not ids and session is not None:
        tasks = getattr(session, "tasks", None) or {}
        for task in tasks.values():
            gid = str(getattr(task, "gdd_ref", "") or "").strip().lower()
            if gid and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", gid) and ".." not in gid:
                path = f"game/src/modules/{gid}/"
                if path not in ids:
                    ids.append(path)
    return sorted(ids)


def runtime_write_scope(
    engine: Any = None,
    *,
    bundle: Any = None,
    session: Any = None,
) -> List[str]:
    """Single source of truth for the INTEG-RUNTIME write scope.

    HTML-family engines share the explicit file/dir list and may be narrowed to
    the project's real GDD module dirs when ``bundle``/``session`` are supplied.
    Godot uses its own engine scope.  Callers in L2/L3/release planning must use
    this function instead of maintaining private copies of the path lists.
    """
    if engine_family(engine) == "godot":
        return list(GODOT_WRITE_SCOPE)
    base = list(WRITE_SCOPE)
    if bundle is not None or session is not None:
        module_dirs = _project_module_dirs(bundle=bundle, session=session)
        if module_dirs:
            idx = base.index("game/src/modules/") if "game/src/modules/" in base else len(base) - 1
            base = [p for p in base if p != "game/src/modules/"]
            for off, mdir in enumerate(module_dirs):
                if mdir not in base:
                    base.insert(idx + off, mdir)
    return base


def required_files_for(engine: Any = None) -> List[str]:
    return list(GODOT_REQUIRED_FILES if engine_family(engine) == "godot" else REQUIRED_FILES)


def required_test_files_for(engine: Any = None) -> List[str]:
    return list(
        GODOT_REQUIRED_TEST_FILES if engine_family(engine) == "godot" else REQUIRED_TEST_FILES
    )


def forbidden_paths_for(engine: Any = None) -> List[str]:
    return list(GODOT_FORBIDDEN_PATHS if engine_family(engine) == "godot" else FORBIDDEN_PATHS)


def is_integ_task(task_id: Any) -> bool:
    return str(task_id or "") == TASK_ID


def system_req_ids_from_bundle(bundle: Any) -> Optional[List[str]]:
    """Sorted SYS req ids from a handoff bundle, or None when the bundle is unknown."""
    if bundle is None:
        return None
    table = getattr(bundle, "system_requirements", None)
    if table is None:
        return None
    deliverables = getattr(table, "stage_deliverables", None)
    if not deliverables:
        return []
    ids: List[str] = []
    for item in deliverables:
        if isinstance(item, dict):
            rid = str(item.get("req_id") or "").strip()
        else:
            rid = str(getattr(item, "req_id", "") or "").strip()
        if rid:
            ids.append(rid)
    return sorted(set(ids))


def declaration_paths_for(sys_req_ids: Sequence[str]) -> List[str]:
    return [
        f"game/src/systems/{str(rid).lower()}/{str(rid).lower()}_system.json"
        for rid in sys_req_ids
        if str(rid).strip()
    ]


def _req_ids_from_bundle(bundle: Any, attr: str) -> List[str]:
    table = getattr(bundle, attr, None) if bundle is not None else None
    deliverables = getattr(table, "stage_deliverables", None) if table is not None else None
    if not deliverables:
        return []
    ids: List[str] = []
    for item in deliverables:
        if isinstance(item, dict):
            rid = str(item.get("req_id") or "").strip()
        else:
            rid = str(getattr(item, "req_id", "") or "").strip()
        if rid:
            ids.append(rid)
    return sorted(set(ids))


def _req_ids_from_session(session: Any, kind: TaskKind) -> List[str]:
    tasks = getattr(session, "tasks", None) or {}
    return sorted({
        str(task.req_id) for task in tasks.values()
        if getattr(task, "kind", None) == kind and getattr(task, "req_id", None)
    })


def integ_params(session: Any = None, bundle: Any = None) -> Dict[str, Any]:
    """从 session/bundle 推导联调参数（引擎、SYS/NAR/ART/AUD 需求、契约事件）。"""
    profile = getattr(session, "tech_profile", None) if session is not None else None
    engine = getattr(profile, "engine_plugin_id", None)

    def _ids(attr: str, kind: TaskKind) -> List[str]:
        if bundle is not None and getattr(bundle, attr, None) is not None:
            return _req_ids_from_bundle(bundle, attr)
        return _req_ids_from_session(session, kind)

    sys_ids = _ids("system_requirements", TaskKind.SYS)
    nar_ids = _ids("narrative_requirements", TaskKind.NAR)
    art_ids = _ids("art_requirements", TaskKind.ART)
    aud_ids = _ids("audio_requirements", TaskKind.AUD)
    contract = getattr(session, "state_events", None) if session is not None else None
    event_ids = [str(e.id) for e in (getattr(contract, "events", None) or []) if getattr(e, "id", None)]
    input_ids = [str(i.id) for i in (getattr(contract, "inputs", None) or []) if getattr(i, "id", None)]
    return {
        "engine": engine,
        "engine_family": engine_family(engine),
        "system_req_ids": sys_ids,
        "narrative_req_ids": nar_ids,
        "art_req_ids": art_ids,
        "audio_req_ids": aud_ids,
        "event_ids": event_ids,
        "input_ids": input_ids,
        "write_scope": runtime_write_scope(engine),
        "required_files": required_files_for(engine),
        "required_test_files": required_test_files_for(engine),
        "forbidden_paths": forbidden_paths_for(engine),
    }


def guidance_note_for(params: Dict[str, Any]) -> str:
    raw_sys_ids = params.get("system_req_ids")
    sys_ids = list(raw_sys_ids or [])
    if params.get("engine_family") == "godot":
        entry = "Godot 主场景（game/scenes/main.tscn + game/src/main.gd）"
    else:
        entry = "运行时入口（game/src/main.js）"
    if raw_sys_ids is None:
        systems = (
            f"按项目实际需求与契约面，把已合入 SYS 系统声明（如有）与叙事/美术/音频 "
            f"generated 索引真正接入{entry}。")
    elif sys_ids:
        systems = f"把已合入 SYS 系统声明（{'、'.join(sys_ids)}）与叙事/美术/音频 generated 索引真正接入{entry}。"
    else:
        systems = (
            f"本项目无 SYS 系统需求：只把叙事/美术/音频 generated 索引与已合入内容接入{entry}，"
            "不得编造系统声明、状态机或业务规则。")
    return (
        "INTEG-RUNTIME 正式联调包：" + systems
        + "只消费 *_system.json / generated 索引 / module_binding，禁止改写它们；"
        "反馈选择按索引 binds/when 通用解析，禁止硬编码 line/asset id。"
        + VISUAL_CONTRACT_RUNTIME_GUIDANCE
        + GENERIC_2D_QUALITY_GUIDANCE
    )


def default_guidance_for(engine: Any = None) -> str:
    """任务记录模板（尚无 session/bundle）使用的通用 guidance 文本。"""
    return guidance_note_for({
        "engine": engine,
        "engine_family": engine_family(engine),
        "system_req_ids": None,
    })


def acceptance_criteria_for(params: Dict[str, Any]) -> List[Dict[str, str]]:
    """按项目实际需求推导的联调 AC（6 条，id 与旧口径一致）。"""
    sys_ids = list(params.get("system_req_ids") or [])
    nar_ids = list(params.get("narrative_req_ids") or [])
    declarations = declaration_paths_for(sys_ids)
    godot = params.get("engine_family") == "godot"
    media = "叙事/美术/音频"
    if godot:
        ac1 = (
            "构建/冒烟不回归：总合流 INTEG.BUILD.SMOKE 实跑通过，"
            "game/project.godot 含 config_version=5 且 run/main_scene 指向 "
            "res://scenes/main.tscn，主场景以 ext_resource 引用 "
            "res://src/main.gd，现有骨架事实保持等价成立。")
        ac3 = (
            "入口可加载：game/scenes/main.tscn 为合法 [gd_scene]，"
            "game/src/main.gd 为实质 GDScript 入口（extends 节点类、"
            "_ready 初始化联调接线），Godot 无头导入/冒烟不报错；"
            "并满足真实入口契约 real-entry/v1：主场景根节点暴露 var se_state: String"
            "（只允许精确取 ready/playing/paused/won/lost，禁止 :后缀，业务阶段写 "
            "se_phase）与 func se_drive(action: String) -> void，驱动真实玩法推进到 "
            "won/lost，禁止只翻状态造假。" + ENTRY_INITIAL_STATE_CONTRACT)
        ac6 = (
            "输入与路径正确：玩家输入经统一适配层转换为契约输入 "
            "{input: id, seq} 再推进共享状态，seq 单调递增且由状态推导；"
            "资源/索引路径用 res:// 相对 game/ 根解析，无盘符/绝对路径/"
            "../ 逃逸。" + GODOT_FINISH_RULE + ENTRY_INITIAL_STATE_CONTRACT)
    else:
        ac1 = (
            "构建/冒烟不回归：总合流 INTEG.BUILD.SMOKE 实跑通过，"
            "game/index.html 以 script 标签引用 ./src/main.js，现有 build/smoke "
            "脚本断言的骨架事实（契约 ID 声明等）保持等价成立。")
        ac3 = (
            "入口可加载：main.js 顶层 DOM 访问带 typeof document/window 环境"
            "守卫，Node 直接 import 不崩；必交付 game/tests/integration/"
            "main_dom_smoke.test.mjs，带 DOM 桩（document/window/canvas/"
            "fetch）冒烟 import 并初始化不抛错；漏交静态门整包拒绝；"
            "并满足真实入口契约 real-entry/v1：game/index.html 含可点击 "
            "<button data-testid=\"game-start\" type=\"button\"> 与 <output "
            "data-testid=\"game-state\" data-game-state=\"<派生入口初值>\">，"
            "data-game-state 只允许精确取 ready/playing/paused/won/lost"
            "（禁止 :后缀，业务阶段写 data-game-phase），点击驱动真实核心玩法"
            "推进到 won/lost（禁止空壳硬写终局字面量）。"
            + ENTRY_INITIAL_STATE_CONTRACT
            + HTML_MAIN_EXPORT_CONTRACT
            + HTML_PLAYABILITY_PROBE_CONTRACT
        )
        ac6 = (
            "输入适配与路径正确：玩家输入经统一适配层转换为契约输入 "
            "{input: id, seq}（按 integ_reference 中实际契约/输入模块形状适配，"
            "顺序为入队/轮询后转换为 {input, seq} 再交规则运行时推进，禁止臆造"
            "不存在的导出名），seq 单调递增且由状态推导；索引 file 路径剥掉 "
            "game/ 前缀后相对 index.html 解析。"
            + ENTRY_INITIAL_STATE_CONTRACT
            + HTML_MAIN_EXPORT_CONTRACT
        )
    test_file = required_test_files_for(params.get("engine"))[0]
    if sys_ids:
        ac2 = (
            f"集成测试闭环：必交付 {test_file}，构造纯运行时核心后注入开局"
            "事件（以 state_event_contract/需求为准）并喂入输入序列，断言"
            f"共享状态真实变化且{media}反馈由 generated 索引解析选出（非空、"
            "来自索引条目），失败以非零退出码结束；静态门按平台合并后的整包"
            "校验必备文件（增量返工模式下未改动写域文件由平台自动保留合并，"
            "可显式 delete_paths 删除），缺必备文件整包拒绝。systems 只能用真实声明：该测试"
            "须加载 " + " 与 ".join(declarations) + " 原文件，集成测试文件"
            "禁止内嵌 transitions/on_input/on_event 自造声明定义（静态门"
            "整包拒绝并点名）；按真实声明逐条断言 "
            + "、".join(sys_ids) + " 的 transitions 语义（方向以声明原文为准，"
            "不得凭记忆改写期望）。")
        ac5 = (
            "全系统与索引数据驱动接入：全部已合入 SYS 系统声明（"
            + "、".join(sys_ids) + "）注册进统一 systems 数组并在同一共享"
            f"状态上推进；{media}反馈按 generated 索引的 binds/when 通用"
            "解析，不硬编码任何具体 line_id/asset_id/台词文本。")
    else:
        ac2 = (
            f"集成测试闭环：必交付 {test_file}，断言入口可加载、已合入内容"
            f"（叙事需求 {'、'.join(nar_ids) if nar_ids else '无'} 等）经 "
            f"generated 索引解析选出{media}反馈（非空、来自索引条目），失败"
            "以非零退出码结束；静态门按平台合并后的整包校验必备文件"
            "（增量返工模式下未改动写域文件由平台自动保留合并，可显式 "
            "delete_paths 删除），缺必备文件整包拒绝。本项目无 SYS：测试不得内嵌 transitions/on_input/"
            "on_event 自造系统声明，也不得断言不存在的系统状态变化。")
        ac5 = (
            "索引数据驱动接入：本项目无 SYS 系统需求，不得编造系统声明/"
            f"状态机/业务规则；{media}反馈按 generated 索引的 binds/when "
            "通用解析，不硬编码任何具体 line_id/asset_id/台词文本；无索引"
            "条目时反馈为空但不抛错。")
    ac5 = ac5 + " " + GENERIC_2D_QUALITY_AC_SUMMARY
    texts = [
        ac1,
        ac2,
        ac3,
        INTEG_RUNTIME_AC4_TEXT,
        ac5,
        ac6,
    ]
    return [{"ac_id": f"{TASK_ID}-AC{i + 1}", "text": text} for i, text in enumerate(texts)]


def integ_acceptance_criteria(params: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """联调验收条款入口（含真实入口契约 real-entry/v1 条款）。"""
    return acceptance_criteria_for(params or {})


def enrich_context(ctx: Dict[str, Any], session: Any, bundle: Any) -> Dict[str, Any]:
    """给 pack_task_context 的空 SYS 上下文补联调需求/AC/契约面（原地修改）。

    Shared L2/L3-compatible helper: orchestrator packages INTEG-RUNTIME context
    through this function instead of importing ``execution_plane``.
    """
    contract = getattr(session, "state_events", None)
    params = integ_params(session, bundle)
    modules: List[str] = []
    try:
        modules = list(dict.fromkeys(m.gdd_id for m in bundle.gdd_index.modules))
    except Exception:  # 合成 bundle 形状异常时不阻断，提示仍自洽
        pass
    ctx["acceptance_criteria"] = acceptance_criteria_for(params)
    ctx["requirement"] = {
        "task_id": TASK_ID,
        "title": TITLE,
        "summary": TITLE,
        "engine": params["engine"],
        "engine_family": params["engine_family"],
        "write_scope": list(params["write_scope"]),
        "forbidden_paths": list(params["forbidden_paths"]),
        "system_req_ids": list(params["system_req_ids"]),
        "narrative_req_ids": list(params["narrative_req_ids"]),
        "art_req_ids": list(params["art_req_ids"]),
        "audio_req_ids": list(params["audio_req_ids"]),
        "gdd_module_ids": modules,
    }
    if contract is not None:
        ctx["state_event_contract"] = {
            "states": [{"id": s.id} for s in contract.states],
            "events": [{"id": e.id} for e in contract.events],
            "inputs": [{"id": i.id, "req_id": i.req_id} for i in contract.inputs],
        }
    out = dict(ctx.get("output_contract") or {})
    for key in _SYS_DECLARATION_CONTRACT_KEYS:
        out.pop(key, None)
    out["required_files"] = list(params["required_files"])
    out["max_files"] = max(int(out.get("max_files") or 0), 16)
    out.pop("transitions_rule", None)
    declarations = declaration_paths_for(params["system_req_ids"])
    if declarations:
        declaration_note = (
            "集成测试禁止内嵌 transitions/on_input/on_event 自造声明，"
            "runtime_integration 必须加载真实 " + " 与 ".join(declarations)
            + " 原文件，违者静态门整包拒绝并点名。")
    else:
        declaration_note = (
            "本项目无 SYS：集成测试禁止内嵌 transitions/on_input/on_event "
            "自造系统声明，不得编造系统逻辑。")
    out["notes"] = (
        "必交付 " + "、".join(params["required_files"])
        + "；静态门按平台合并后的整包校验，缺必备文件整包拒绝"
        + "（增量返工模式下未改动写域文件由平台自动保留合并，可显式 "
        "delete_paths 删除旧文件）。"
        + declaration_note
        + "核心放写域内（" + "、".join(params["write_scope"]) + "）。")
    ctx["output_contract"] = out
    guidance = guidance_note_for(params)
    notes = [n for n in (ctx.get("guidance_notes") or []) if n != guidance]
    if guidance not in notes:
        notes.append(guidance)
    ctx["guidance_notes"] = notes
    ctx["integ_params"] = {
        key: params[key] for key in (
            "engine", "engine_family", "system_req_ids", "narrative_req_ids",
            "art_req_ids", "audio_req_ids", "event_ids", "input_ids",
            "write_scope", "required_files", "required_test_files",
            "forbidden_paths")
    }
    return ctx


def production_task_ids(task_ids: Iterable[str]) -> List[str]:
    """规范化 INTEG-RUNTIME 的生产任务依赖（与 L3 ``build_task`` 同序同集）。"""
    return sorted({str(tid) for tid in task_ids if str(tid).strip()})


def build_runtime_integration_task(production_ids: Iterable[str], engine=None) -> TaskRecord:
    """Construct the L2 INTEG-RUNTIME task record.

    Field-by-field parity with ``execution_plane.integ_runtime.build_task`` is
    asserted by tests; changing either side without the other fails CI.
    """
    return TaskRecord(
        task_id=TASK_ID,
        title=TITLE,
        kind=TaskKind.SYS,
        dev_stage="DEV_STAGE_3",
        role="ROLE_TECH_LEAD",
        req_id=None,
        gdd_ref=None,
        priority="P0",
        depends_on=production_task_ids(production_ids),
        writable_paths=list(runtime_write_scope(engine)),
        guidance_notes=[default_guidance_for(engine)],
    )

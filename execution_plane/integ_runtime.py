"""正式运行时联调包（INTEG-RUNTIME）定义：组/任务/写域/提示/上下文注入。

背景：TECH-001 骨架的 main.js 是占位接线，已合入的 SYS 系统声明与
叙事/美术/音频 generated 索引从未真正接入运行时，QA-FINAL 因此打回
「运行时未联调」。既有 INTEG-GDD-* 控制面任务只覆盖模块边界，没有生产组
能改运行时入口。

本模块把联调做成正式任务包：TG-INTEG-RUNTIME 组 + INTEG-RUNTIME 任务
（system 工种），走与其它组完全相同的 生产 -> 审校 -> 候选 -> 总合流
通道。任务 kind=SYS、req_id=None、gdd_ref=None：
- kind=SYS 使其归 system 工种（生产/审校/升级档都复用程序线）；
- req_id=None 使 L1 不跑不存在的 SYS 场景回放、上下文不冒充某条 SYS 需求；
- gdd_ref=None 使总合流不重写 module_binding、不跑 INTEG-<module> L1
  （那两个控制面节点保持原样），generated 索引照常由合流器再生。

写域：运行时入口文件 + modules/ 运行时模块目录 + 集成测试目录。系统声明
（*_system.json）、generated 索引、module_binding 与 contracts 明确禁写——
联调只消费它们，不改它们。
"""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
import yaml

from se_contracts.entry_contract import (
    check_godot_entry_contract,
    check_html_entry_contract,
)
from se_contracts.schemas import TaskKind, TaskRecord
from se_contracts.state_owner import atomic_write_text
from se_contracts.write_scope import is_path_allowed
from se_contracts.integ_runtime_contract import (
    CHECKPOINT,
    ENTRY_INITIAL_STATE_CONTRACT,
    FORBIDDEN_PATHS,
    GENERIC_2D_QUALITY_AC_SUMMARY,
    GENERIC_2D_QUALITY_GUIDANCE,
    GENERIC_2D_QUALITY_REVIEW,
    GENERIC_2D_QUALITY_RULES,
    GODOT_FINISH_RULE,
    GODOT_FORBIDDEN_PATHS,
    GODOT_REQUIRED_FILES,
    GODOT_REQUIRED_TEST_FILES,
    GODOT_WRITE_SCOPE,
    GROUP_ID,
    HTML_MAIN_EXPORT_CONTRACT,
    HTML_PLAYABILITY_PROBE_CONTRACT,
    INTEG_RUNTIME_AC4_TEXT,
    REQUIRED_FILES,
    REQUIRED_TEST_FILES,
    RUNTIME_MEDIA_GUIDANCE,
    TASK_ID,
    TITLE,
    VISUAL_CONTRACT_RUNTIME_GUIDANCE,
    VISUAL_CONTRACT_RUNTIME_REVIEW,
    VISUAL_CONTRACT_RUNTIME_RULES,
    WRITE_SCOPE,
    acceptance_criteria_for,
    default_guidance_for,
    declaration_paths_for as _declaration_paths,
    engine_family,
    enrich_context,
    forbidden_paths_for,
    guidance_note_for,
    integ_acceptance_criteria,
    integ_params,
    is_runtime_managed_forbidden,
    required_files_for,
    required_test_files_for,
    runtime_write_scope,
)
from se_contracts.limits import (
    ART_MANIFEST_BINDS_CHARS,
    ART_MANIFEST_COMPACT_CHARS,
    ART_MANIFEST_COMPACT_MAX_ENTRIES,
    ART_MANIFEST_FIELD_CHARS,
    clip_head_tail,
)

logger = logging.getLogger(__name__)

_TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "se_contracts" / "templates"
RULE_RUNTIME_TEMPLATE = _TEMPLATE_DIR / "rule_runtime.mjs"
HTML5_MEDIA_RUNTIME_TEMPLATE = _TEMPLATE_DIR / "html5_media_runtime.mjs"
PLATFORM_RULE_RUNTIME_REL = "game/src/platform/rule_runtime.mjs"
PLATFORM_HTML5_MEDIA_RUNTIME_REL = "game/src/platform/html5_media_runtime.mjs"


def _resolve_engine_plugin(engine_plugin_id: Optional[str] = None):
    """解析引擎插件实例（兼容已发现但非默认的插件，失败安全返回 None）。"""
    try:
        from engine_plugins.registry import get_engine_plugin_registry

        registry = get_engine_plugin_registry()
    except Exception as exc:
        logger.warning("无法初始化引擎插件注册表: %s", exc)
        return None
    pid = str(engine_plugin_id or "").strip().lower() or None
    if pid:
        plugin = registry.get(pid)
        if plugin is not None:
            return plugin
        try:
            return registry.resolve(pid)
        except Exception as exc:
            logger.warning("未找到引擎插件 %s: %s", pid, exc)
            return None
    try:
        return registry.resolve(None)
    except Exception as exc:
        logger.warning("无法解析默认引擎插件: %s", exc)
        return None


def _plugin_media_guidance(engine_plugin_id: Optional[str] = None) -> str:
    plugin = _resolve_engine_plugin(engine_plugin_id)
    if plugin is None:
        return ""
    try:
        return str(plugin.get_runtime_media_guidance() or "").strip()
    except Exception as exc:
        logger.warning("读取引擎插件 %s 媒体规范失败: %s", engine_plugin_id, exc)
        return ""


def verify_workspace_playability(
    workspace: Path,
    *,
    engine_plugin_id: Optional[str] = None,
    timeout_sec: float = 25.0,
) -> Dict[str, Any]:
    """跨引擎可玩性硬门入口：委托给对应 EnginePlugin.verify_playable_entry()。"""
    plugin = _resolve_engine_plugin(engine_plugin_id)
    if plugin is None:
        pid = str(engine_plugin_id or "unknown").strip().lower() or "unknown"
        return {
            "ok": True,
            "skipped": True,
            "engine_plugin_id": pid,
            "checks": {},
            "failures": [],
            "details": {"reason": f"engine_plugin_unavailable:{pid}"},
        }
    return plugin.verify_playable_entry(Path(workspace), timeout_sec=timeout_sec)


def provision_html5_platform_runtime(workspace: Path) -> List[str]:
    """将平台受管只读 HTML5 运行时模板（规则运行时 + 实时媒体宿主）落盘到工作区。"""
    root = Path(workspace)
    written: List[str] = []
    for src, rel in (
        (RULE_RUNTIME_TEMPLATE, PLATFORM_RULE_RUNTIME_REL),
        (HTML5_MEDIA_RUNTIME_TEMPLATE, PLATFORM_HTML5_MEDIA_RUNTIME_REL),
    ):
        if not src.is_file():
            continue
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, src.read_text(encoding="utf-8"))
        written.append(rel)
    return written

INTEGRATION_TEST_DIR = "game/tests/integration/"
RUNTIME_TEST_FILE = REQUIRED_TEST_FILES[0]

#: 静态残留扫描（生产侧检查 + 总合流确定性门共用）。
RESIDUE_MARKERS = ("SKELETON", "placeholder", "占位", "TODO", "FIXME", "未实现")

#: JSON 元数据说明字段（非运行时渲染文本）：仅用于解释用途/禁止事项，不得
#: 因其中出现“占位”等字眼被机械判为未实现占位符。仅对 .json 候选文件生效。
JSON_METADATA_NOTE_KEYS = frozenset({
    "note", "notes", "comment", "comments", "description", "descriptions",
    "remark", "remarks", "memo", "annotation", "annotations",
})


def strip_json_metadata_notes(text: str) -> str:
    """Return a residue-scan view of a JSON document without metadata notes.

    Non-runtime metadata/explanation fields (``note`` / ``comment`` /
    ``description`` etc.) are dropped from the scan so wording such as
    “仅音效字幕占位，禁用于界面” is not misclassified as an unimplemented
    placeholder. Runtime-visible fields (``text`` / ``label`` / code) remain
    untouched; invalid JSON falls back to raw text (fail-closed).
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return text

    def _clean(value: Any) -> Any:
        if isinstance(value, dict):
            cleaned: Dict[str, Any] = {}
            for key, item in value.items():
                if str(key).strip().lower() in JSON_METADATA_NOTE_KEYS:
                    cleaned[key] = ""
                else:
                    cleaned[key] = _clean(item)
            return cleaned
        if isinstance(value, list):
            return [_clean(item) for item in value]
        return value

    try:
        return json.dumps(_clean(data), ensure_ascii=False)
    except (TypeError, ValueError):
        return text

def produce_rules_for(
    params: Dict[str, Any], incremental_rework: bool = False,
) -> str:
    """参数化生产提示：只引用本项目真实 SYS/NAR/事件，不带其它项目语义。

    ``incremental_rework=True`` 时系统提示只下发「增量返工修补」口径：
    只需返回需修改/新增文件，未改动写域文件由平台自动保留合并，绝不再出现
    「整包替换/必须完整重交全部必备文件/漏交即删除」等自相矛盾指令。
    ``incremental_rework=False``（首轮生产或非增量模式）保留首轮必交付说明。
    """
    sys_ids = list(params.get("system_req_ids") or [])
    declarations = _declaration_paths(sys_ids)
    events = list(params.get("event_ids") or [])
    godot = params.get("engine_family") == "godot"
    scope = "、".join(params.get("write_scope") or [])
    required = "、".join(params.get("required_files") or [])
    plugin_id = str(params.get("engine_plugin_id") or params.get("engine") or "").strip().lower()
    if not plugin_id:
        plugin_id = "godot4-2d" if godot else "html5-web"
    media_guidance = _plugin_media_guidance(plugin_id)
    if not godot and not media_guidance:
        media_guidance = RUNTIME_MEDIA_GUIDANCE
    if godot:
        entry_rules = (
            "入口形态：game/project.godot（config_version=5、run/main_scene="
            "res://scenes/main.tscn）、game/scenes/main.tscn（[gd_scene] + "
            "ext_resource 引用 res://src/main.gd）、game/src/main.gd 为实质"
            "入口脚本；联调核心放 game/scripts/，场景放 game/scenes/。"
            "集成测试 game/tests/integration/runtime_integration.gd 为可无头"
            "运行的 GDScript（extends SceneTree 或等价入口，失败 quit(非零)）。"
            "规则求值必须 const RuleRuntime = preload(\"res://tools/rule_runtime.gd\") "
            "并先实例化再调用 RuleRuntime.new().create_runtime(spec)（create_runtime 是实例方法，"
            "严禁直接写 RuleRuntime.create_runtime(spec)），再用返回实例调用 init() / "
            "step(state, action, dt_ms = 0.0)，禁止自写 "
            "when_state 算子匹配器；game/tools/ 是平台受管只读面。"
            + GODOT_FINISH_RULE
            + ENTRY_INITIAL_STATE_CONTRACT
            + media_guidance)
    else:
        module_dirs = [p for p in (params.get("write_scope") or []) if str(p).startswith("game/src/modules/") and str(p).endswith("/")]
        module_dir_hint = module_dirs[0] if module_dirs else "game/src/modules/<模块ID>/"
        entry_rules = (
            "入口形态：纯运行时核心放写域模块目录（如 "
            f"{module_dir_hint}），main.js 只做薄装配（取 DOM、fetch、"
            "绑事件、渲染），核心以依赖注入接收 systems 声明与 generated "
            "数据，浏览器与集成测试共用同一核心；顶层访问 document/window/"
            "canvas 前加 typeof 守卫，Node import 全部产物不崩。规则求值必须 "
            "import 平台共享规则运行时 game/src/platform/rule_runtime.mjs"
            "（createRuntime(spec) 后 init/step/tick/stepFrame）："
            "严格遵守 rule_runtime.mjs 真实 API 契约——"
            "(a) canonInput(str) 只接受字符串输入 ID（严禁传 action 对象，否则变 \"[object Object]\"），"
            "rt.step() 内部已自动规范化 action.input；"
            "(b) step/tick/stepFrame 返回值固定为 { state, emitted, diagnostics, dt_ms }，"
            "读取事件必须读 result.emitted（不是 events/emitted_events）；"
            "(c) 实时时间推进（tick_rules/on_tick）必须调用 rt.tick(state, dtMs) 或 "
            "rt.stepFrame(state, actions, dtMs)（rt.step 只处理单动作，不执行 tick_rules）。"
            "禁止手写 when_state 算子匹配器或另一套求值；game/src/platform/ 是"
            "平台受管只读面，禁止产出/修改。"
            + media_guidance
            + ENTRY_INITIAL_STATE_CONTRACT
            + HTML_MAIN_EXPORT_CONTRACT
            + HTML_PLAYABILITY_PROBE_CONTRACT
            + "web-canvas-ts 改版/返工改写 game/src/main.js 时不要保留自动生成头"
            "注释（// Generated from src/main.ts by tools/build.mjs）：build.mjs 只在"
            "main.js 缺失或与 src/main.ts 产物逐字节完全一致时才生成写入，已实质改写"
            "的 main.js 即使保留首行注释也不会被覆写；删掉该头注释可避免被误判为骨架。"
            + "集成测试必交付 "
            "game/tests/integration/runtime_integration.test.mjs 与 "
            "main_dom_smoke.test.mjs（node 可直跑、无第三方包、禁 jsdom、禁 "
            "import.meta patch/globalThis.import 改写模块解析，不改 "
            "package.json；后者带 DOM 桩冒烟 import+初始化不抛错）。")
    if sys_ids:
        systems_rules = (
            "systems 数组：game/src/systems/ 下每个 *_system.json（"
            + "、".join(sys_ids) + "）逐个注册进统一 systems 数组，同一共享"
            "状态按确定性顺序推进 inputs 与 inject_event；初始值取契约/声明"
            "默认值，业务规则由声明 transitions 数据驱动，不在运行时重写 "
            "SYS 分支、不改声明本身。集成测试只能用真实声明：加载 "
            + " 与 ".join(declarations)
            + " 原文件注入（文件名逐字出现；HTML 用 fs readFileSync/readFile + JSON.parse 或 import，"
            "Godot 用 FileAccess + JSON.parse_string），禁止内嵌 transitions/on_input/"
            "on_event 自造声明定义（对象字面量/JSON 字符串/赋值改写都不行，"
            "静态门扫描整包拒绝并点名）；按真实声明逐条断言 transitions "
            "语义，期望方向以声明原文为准。")
    else:
        systems_rules = (
            "本项目无 SYS 系统需求：不得编造 *_system.json、transitions、"
            "状态机或业务规则，不得在集成测试内嵌 transitions/on_input/"
            "on_event 自造声明；联调只接 generated 索引与已合入内容。")
    if godot and sys_ids:
        systems_rules += (
            "主场景根脚本暴露 se_state 和 se_drive(action)，把交互映射到声明的输入与 mode。"
            "按回放器顺序执行全部匹配规则，when_state 支持字面量和 eq/ne/lt/lte/gt/gte/in，注入事件不计入产出，"
            "带符号增量应用 clamp，收集 emit_events。持续交互按固定步长驱动。"
            "se_drive 映射硬规矩：禁止把 input_id 写死为单一字面量（如 \"se_drive\"）——"
            "各 SYS 声明的输入命名不一致（IN_PRESS/IN_IN_PRESS/se_drive/IN_SE_DRIVE 并存），"
            "se_drive(action) 必须通用派发：对全部已注册声明，凡输入 id 规范化"
            "（剥重复 IN_ 前缀、转小写）后等于 action，或其 transitions 带 mode==action，"
            "都以该声明原始 on_input 推进；action=finish 时命中带 mode=finish 的规则；"
            "声明无 mode=finish 规则、只有玩法输入（如 IN_BTN_PRESS/RELEASE）时，"
            "finish 别名必须模拟声明的真实输入序列：按 transitions 的 when_state/"
            "set_state/clamp 推导（如 press 多次使进度量达到 release 终局转移的"
            "阈值、再 release），逐个原始 on_input 推进同一共享状态直至终局转移"
            "把状态置 won，有界防死循环；禁止 finish 直接赋 won 绕过 when_state。"
            "无 mode 的规则与回放器同语义：on_input 规范化后为 se_drive 且无 mode 的"
            "when_state 转移是状态驱动规则，每次 se_drive(any action) 都必须按声明顺序"
            "求值（只看 when_state 是否满足），禁止要求 mode==action 才命中——否则"
            "进度量满值后终局状态转移永不触发，真实入口 finish"
            "后状态停在 playing。无 on_input 只有 when_state 的转移同理每次驱动求值。"
            "when_state 的键即状态 id 本身，逐键取共享状态同名值比较，禁止把键写死为 "
            "se_state 或找不到操作符就默认 true。开局禁止注入终局/完成类事件"
            "（如终局/完成事件）作弊保证反馈非空，事件只能由 transitions "
            "emit_events 真实产出后进入反馈解析。GDScript 类型硬规矩：无返回"
            "类型标注的函数返回值是 Variant，调用处禁止用 := 推断赋值"
            "（编译错误 Cannot infer the type），一律用 = 或给函数标注返回"
            "类型；字典/数组元素取值同理不用 :=。集成测试必须：经入口"
            " inject_event 接口注入契约开局事件（入口提供该接口时）；逐条"
            "断言声明 transitions 语义，含 mode 分支（如 mode=similar 的"
            "惩罚状态变化与 emit 事件）；含 await 的测试函数必须被 await "
            "后才退出，禁止同步调用协程；反馈断言按叙事/美术/音频分类，"
            "只统计带 when/binds 且命中选出的条目，无 when/binds 的常驻条目"
            "不计入闭环证据。")
    event_rules = (
        "开局/注入事件只用 state_event_contract 中真实存在的事件（"
        + ("、".join(events) if events else "本项目契约无事件，则不注入任何编造事件")
        + "），经普通事件通道注入（不直接改 ST_ 字段），重复初始化/读档"
        "不重复注入。")
    if incremental_rework:
        required_block = (
            f"必交付文件清单：{required}。本轮为返工增量修补：最终交付包仍须"
            "具备上述全部文件，但本轮只需在 files 中返回需要修改或新增的文件"
            "（须为该文件完整新内容），未列出的上一版写域文件将由平台自动原样"
            "保留合并（如需显式删除旧文件可附加 \"delete_paths\":[\"...\"]），"
            "不会因未重交而删除旧文件；静态门以平台合并后的整包为准。"
        )
        rework_block = (
            "【返工增量修补模式】integ_reference 中标有 "
            "source=\"previous_rejected_version\" 的条目来自你上一版提交"
            "（若该条目 truncated=true 则只是截断摘录，不是完整原文）；"
            "context.previous_rejected_candidate 是上一版被拒候选的完整返工"
            "上下文：failed_files 列出本轮失败检查定位到的候选文件，"
            "full_files 给出可直接使用的上一版完整文件原文，files 汇总全部"
            "候选文件（inclusion 为 full/omitted）及是否失败文件，"
            "diff_summary 给出上一版相对上一轮版本或基线 head 的差异；"
            "完整失败详情见 previous_feedback。请先读失败详情并核对失败点"
            "涉及的实现文件与测试文件（勿只看被点名的测试文件或截断摘录），"
            "定位根因后在上一版原文基础上只改需要修改的文件，"
            "严禁整包重抄未改动文件以免触发输出长度截断，不得重写/重构/"
            "改名/删减已通过断言；若失败来自候选自测，按公开契约修复运行时"
            "根因或修正测试驱动方式使其真实反映时序，禁止靠删除/放宽断言"
            "让自测变绿；唯一例外是旧集成测试里的内嵌自造声明，必须删除改"
            "加载真实声明（无 SYS 时直接删除），其余断言逐字保留。"
        )
    else:
        required_block = (
            f"必交付文件：{required}（整包替换：必须完整重交全部必备文件，"
            "漏交即删除上一版对应文件、静态门整包拒绝）。"
        )
        rework_block = (
            "改版/返工最小修改：integ_reference 已含当前 head 联调写域文件原文"
            "（未标 truncated 即完整原文），在上一版原文基础上只改 "
            "previous_feedback 点名的问题，未提及文件逐字保留重交，不得重写/"
            "重构/改名/删减断言；唯一例外是旧集成测试里的内嵌自造声明，必须"
            "删除改加载真实声明（无 SYS 时直接删除），其余断言逐字保留。"
        )
    return (
        GENERIC_2D_QUALITY_RULES
        + VISUAL_CONTRACT_RUNTIME_RULES
        + "硬性要求（INTEG-RUNTIME 联调，全部满足）：把已合入内容与 generated "
        "索引接进运行时入口，不再写 SYS 系统。integ_reference 是总工程 head "
        "只读摘录，以它核对接口形状，不臆造文件/导出名；未覆盖接口按契约与"
        "索引形状通用处理。"
        + entry_rules
        + systems_rules
        + "generated 反馈：加载 game/src/generated/ 的 narrative/art/audio "
        "索引与 modules_registry，状态/事件变化后按 binds/when 通用解析——"
        "when.state_condition{state_id,values}、when.event_trigger{event_id}、"
        "binds{state_id,value}、binds.event_trigger{event_id}、"
        "binds.state_range{state_id,min,max}（共享状态数值落在 [min,max] "
        "闭区间即命中，state_id 为 se_state 等字符串状态时按其数值编码或"
        "等值比较，缺失状态不命中不抛错）都兼容（字段缺失跳过不抛错），"
        "任一形状未实现即反馈漏选、验收必 FAIL；选中条目交渲染层；严禁"
        "硬编码 line_id/asset_id/台词/资源文件名，反馈只来自索引条目。"
        + event_rules
        + "输入适配：玩家输入逐条转 {input: id, seq} 再推进共享状态，seq "
        "全局单调递增、由共享状态推导（如 nextSeq），禁止模块级可变计数器；"
        "路径相对 game/ 根解析（HTML 索引 file 带 game/ 前缀时剥掉该前缀、"
        "相对 index.html 解析；Godot 用 res://），无盘符/绝对路径/../ 逃逸。"
        "去骨架：产物禁止 SKELETON、placeholder、占位、TODO、未实现与常量"
        "空桩；build/smoke 断言的骨架事实保持等价成立、不回归。确定性："
        "禁止 Date.now、new Date、Math.random、performance.now、"
        "crypto.randomUUID、localeCompare 字面量（GDScript 同理禁止随机/"
        "系统时间驱动业务状态），排序用数值 seq+稳定并列规则。"
        + required_block
        + "集成测试"
        "断言输入->状态/反馈闭环（无 SYS 时只断言入口加载与索引反馈），"
        "失败非零退出，不弱化断言、不在测试重写业务。测试断言硬规矩："
        "禁止恒真/空洞断言（assert(true)、只断言状态非空、断言终局属于"
        "全部可能值集合）；禁止在测试内重写 transitions 推进语义再与自身"
        "比较（自证恒真）——必须驱动真实运行时入口（se_drive/核心推进）"
        "后断言共享状态具体数值/方向真实变化；反馈闭环必须断言叙事/美术/"
        "音频至少一类被 generated 索引解析选出且非空、且选出条目确实来自"
        "索引（与索引条目 id 集合对照），只断言不崩溃判 FAIL。"
        f"写域：files[].path 全在授权写域内（{scope}）；禁产 *_system.json、"
        "game/src/generated/*、module_binding.json、contracts/、"
        "game/contracts/、game/package.json、game/data/、game/assets/。"
        + rework_block
        +
        "输出前逐条自检与 previous_feedback；不返回摘录/省略号/不完整文件。"
    )


def review_note_for(params: Dict[str, Any]) -> str:
    sys_ids = list(params.get("system_req_ids") or [])
    declarations = _declaration_paths(sys_ids)
    required = "、".join(params.get("required_files") or [])
    if sys_ids:
        systems = (
            "全部 SYS 系统声明（" + "、".join(sys_ids) + "）是否都注册进 "
            "systems 数组并在同一共享状态推进；集成测试是否只用真实声明——"
            "须加载 " + " 与 ".join(declarations) + " 原文件，任一集成测试"
            "文件内嵌 transitions/on_input/on_event 自造声明定义必判 FAIL "
            "并点名文件；")
    else:
        systems = (
            "本项目无 SYS：产物是否未编造系统声明/状态机/业务规则，集成"
            "测试是否未内嵌 transitions/on_input/on_event 自造声明；")
    finish = (
        "Godot 入口 se_drive 是否显式处理 action==\"finish\" 且经声明真实"
        "转移序列（如 press 多次达阈值再 release）到达 won，finish 分支"
        "直接 se_state=\"won\"/直写 ST_GAME_STATE=\"won\" 绕玩法、或对 "
        "finish 无分支必判 FAIL；"
        if params.get("engine_family") == "godot" else "")
    return (
        GENERIC_2D_QUALITY_REVIEW
        + VISUAL_CONTRACT_RUNTIME_REVIEW
        + "本任务是 INTEG-RUNTIME 运行时联调包（静态审阅口径）：逐项核对——"
        + finish
        + systems
        + "叙事/美术/音频反馈是否按 generated 索引 binds/when 通用解析且无"
        "硬编码 line_id/asset_id/台词；开局事件是否只用契约真实事件并经"
        "事件通道注入；输入是否适配为 {input:id,seq} 且 seq 单调；资源路径"
        "是否正确；入口是否可加载（HTML 带 Node 环境守卫 / Godot 主场景与"
        "脚本引用正确）；产物是否无 SKELETON/placeholder/占位/TODO/未实现"
        f"残留；必备文件（{required}）是否都在交付清单内（缺一必判 FAIL）"
        "且集成测试真实断言闭环。任一不满足判 FAIL "
        "入口初始状态是否按 SYS 声明 initial_state 派生并合并（脚手架默认值不得"
        "覆盖 SYS 初值）、main.js 导出是否兼容 replay.test.mjs、真实浏览器 7 项"
        "可玩门前置要求（控件在视口内、真实 SVG drawImage 与 telemetry、"
        "AudioContext/<audio> 音频接入）是否满足。任一不满足判 FAIL "
        "并指明文件与位置。"
    )


def scope_override_for(engine: Any = None) -> str:
    return (
        "【写域覆盖规则，优先级最高，与上文冲突时以本条为准】"
        f"本任务授权写域仅为：{'、'.join(runtime_write_scope(engine))}。"
        "返回的每个 files[].path 必须位于上述写域内（文件项只允许该文件本身）；"
        "系统声明 *_system.json、generated 索引、module_binding、contracts、"
        "package.json 与 game/styles/theme_tokens.css 等写域外文件一律不要产出，只读取消费。"
    )


def is_integ_task(task_id: Any) -> bool:
    return str(task_id or "") == TASK_ID


def build_task(production_task_ids: Sequence[str], engine: Any = None) -> TaskRecord:
    """联调任务记录：依赖全部生产任务（组级 depends_on 由 plan 推导）。

    engine 缺省保持 HTML 写域（向后兼容）；Godot 项目传 engine_plugin_id
    得 Godot 写域。调用方未传 engine 时，service 派发处按 session 引擎覆盖。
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
        depends_on=sorted(set(production_task_ids)),
        writable_paths=runtime_write_scope(engine),
        guidance_notes=[default_guidance_for(engine)],
    )


def group_entry(*, business_milestones: Sequence[str], engine: Any = None) -> Dict[str, Any]:
    """auto 计划（无模板）下的联调组条目；模板路径由 plan.py 组装同形条目。"""
    return {
        "group_id": GROUP_ID,
        "group_kind": "integration",
        "gdd_ref": None,
        "task_ids": [TASK_ID],
        "depends_on": [],
        "external_tasks": [],
        "checkpoint": CHECKPOINT,
        "business_milestones": sorted(set(business_milestones)),
        "disciplines_present": ["system"],
        "sample_rates": {},
        "sample_seed": 0,
        "item_policies": {
            TASK_ID: {
                "task_id": TASK_ID,
                "rigidity": "AUTO",
                "landing": "none",
                "write_scope": runtime_write_scope(engine),
                "depends_on": [],
            }
        },
    }


#: 参考摘录：写域文件（原文优先） + 只读消费面（package/系统声明/
#: generated/binding，JSON 结构摘要殿后）。
_REFERENCE_GLOBS = (
    "game/src/systems/*/*_system.json",
    "game/src/generated/*.json",
    "game/src/generated/art_index.yaml",
    "game/src/modules/*/module_binding.json",
)
#: 写域目录项：目录下全部文件进摘录原文（模块 runtime_core 与集成测试
#: 曾因上限被截断/漏出，改版凭记忆重产反复回归）。module_binding.json 是
#: 合流器受管文件、禁写，只以 JSON 摘要出现在只读消费面，不进写域原文清单。
_REFERENCE_WRITE_DIRS = ("game/src/modules/", "game/tests/integration/")
#: Item46 Phase 1A：game/styles.css 纳入 Web 联调写域，联调参考摘录同样暴露其
#: 当前原文（存在才摘录），避免改写样式表时看不到既有主题变量消费。
_REFERENCE_FIXED = ["game/src/main.js", "game/index.html", "game/styles.css"]
#: 参考摘录上限：此前单文件 16000 / 总量 110000 且 JSON 整份注入是联调
#: 生产超时（reasoning 近 10 万字符）主因；精简版单文件 8000/总量 48000
#: 又把 runtime_core（20350 字符）与两集成测试（17203/8745）截断/漏掉，
#: 改版只能凭记忆整包重写、反复退化。现口径：
#: - 写域原文独立预算 ``_WRITE_DOMAIN_CAP``（76000），单文件 64000 覆盖最大
#:   写域文件（对齐 L2 QA 64K 摘录上限）、优先保留入口文件；
#: - 只读 JSON 消费面（*_system.json / generated/*.json /
#:   module_binding.json）独立保底 16000 字符，对每个文件强制
#:   ``_summarize_json`` 结构摘要，绝不再被写域旧代码吃光预算饿死为 0；
#: - 只读平台源码（rule_runtime）保留至少 4000 字符余量；
#: - 总输出仍严格不超过 ``_TOTAL_CAP=96000``，防 reasoning 失控。
_PER_FILE_CAP = 64000
_JSON_SUMMARY_CAP = 6000
_TOTAL_CAP = 96000
_READONLY_JSON_CAP = 16000
_READONLY_SOURCE_FLOOR_CHARS = 4000
_WRITE_DOMAIN_CAP = (
    _TOTAL_CAP - _READONLY_JSON_CAP - _READONLY_SOURCE_FLOOR_CHARS
)
_READONLY_JSON_TRUNCATION_MARKER = (
    "…[只读 JSON 摘要已按预算截断，关键字段/计数见前文，全量数据运行时读取]"
)


def _allocate_excerpt_caps(lengths: Sequence[int], budget: int) -> List[int]:
    """按水位均分把字符预算分给多个条目，短条目用不完的份额回流给长条目。

    ``lengths`` 为每个条目期望的最大摘录长度，返回值每项 <= 期望值且总和
    <= ``budget``；预算足够时全部拿满，不足时每个条目仍保持非空（当
    ``budget >= 条目数``）。纯函数，无项目特判。
    """
    items = [max(0, int(length or 0)) for length in lengths]
    if not items:
        return []
    remaining = max(0, int(budget))
    caps = [0] * len(items)
    if sum(items) <= remaining:
        return list(items)
    open_idx = [idx for idx, length in enumerate(items) if length > 0]
    while open_idx and remaining > 0:
        share = remaining / len(open_idx)
        satisfied = [idx for idx in open_idx if items[idx] <= share]
        if satisfied:
            for idx in satisfied:
                caps[idx] = items[idx]
                remaining -= items[idx]
                open_idx.remove(idx)
            continue
        base, extra = divmod(remaining, len(open_idx))
        for pos, idx in enumerate(open_idx):
            caps[idx] = min(items[idx], base + (1 if pos < extra else 0))
        remaining = 0
        break
    return caps


def _summarize_json(value: Any, depth: int = 0) -> Any:
    """JSON 结构摘要：保留形状与样本，丢弃全量条目。

    dict 保留全部键（深层截断）；list 给 count + 条目键集变体（binds/when
    等形状差异靠它可见）+ 前 2 条样本；长字符串截断。联调运行时按形状通用
    解析、数据运行时 fetch，摘要足够对齐接口。
    """
    if isinstance(value, dict):
        if depth >= 4:
            return {"keys": sorted(value)[:40]}
        return {k: _summarize_json(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        summary: Dict[str, Any] = {"count": len(value)}
        key_sets = sorted({
            ",".join(sorted(item)) for item in value if isinstance(item, dict)
        })
        if key_sets:
            summary["item_key_sets"] = key_sets[:12]
        if value and all(
            not isinstance(v, (dict, list)) for v in value
        ):
            # 标量数组（states/events/inputs/ID 列表）保留更多样本，
            # 让只读契约摘要能看到完整状态/事件表而不仅是前两条。
            summary["sample"] = [
                _summarize_json(v, depth + 1) for v in value[:24]
            ]
        else:
            summary["sample"] = [
                _summarize_json(v, depth + 1) for v in value[:2]
            ]
        return summary
    if isinstance(value, str) and len(value) > 160:
        return value[:160] + "…"
    return value


_ART_MANIFEST_BASENAMES = frozenset({"art_index.json", "art_index.yaml", "art_index.yml"})


def _art_manifest_items(art_data: Any) -> List[Dict[str, Any]]:
    if isinstance(art_data, list):
        return [item for item in art_data if isinstance(item, dict)]
    if not isinstance(art_data, dict):
        return []
    for key in ("items", "assets", "entries", "art_assets", "files"):
        value = art_data.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            out: List[Dict[str, Any]] = []
            for item_key, item_value in value.items():
                if isinstance(item_value, dict):
                    row = dict(item_value)
                    row.setdefault("id", item_key)
                    out.append(row)
            return out
    return []


def _art_entry_layer(role: str, entry: Dict[str, Any]) -> str:
    explicit = str(entry.get("layer") or "").strip()
    if explicit:
        return explicit
    low = role.lower()
    if any(token in low for token in ("background", "backdrop", "bg")):
        return "background"
    if any(token in low for token in ("hud", "ui", "badge", "button", "icon")):
        return "hud"
    if any(token in low for token in ("modal", "settlement", "result", "dialog")):
        return "modal_settlement"
    if any(token in low for token in ("fx", "vfx", "effect", "overlay", "transient", "flash", "stamp")):
        return "motion_vfx"
    if any(token in low for token in ("underlay", "grid", "track", "rail")):
        return "playfield_underlay"
    return "core_entities"


def _art_entry_lifecycle(role: str, entry: Dict[str, Any]) -> str:
    explicit = str(entry.get("lifecycle") or entry.get("life_cycle") or "").strip()
    if explicit:
        return explicit
    low = role.lower()
    if any(token in low for token in ("background", "backdrop", "bg")):
        return "permanent"
    if any(token in low for token in ("fx", "vfx", "effect", "overlay", "transient", "flash", "stamp", "burst")):
        return "event_transient"
    if entry.get("binds") or entry.get("when") or entry.get("variant") or entry.get("state"):
        return "state_bound"
    return "permanent"


def _art_entry_size_px(entry: Dict[str, Any]) -> Any:
    raw = (
        entry.get("size_px")
        or entry.get("size")
        or entry.get("dimensions")
        or entry.get("resolution")
    )
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            return [int(raw[0]), int(raw[1])]
        except (TypeError, ValueError):
            pass
    if isinstance(raw, dict):
        try:
            w = int(raw.get("w") if raw.get("w") is not None else raw.get("width"))
            h = int(raw.get("h") if raw.get("h") is not None else raw.get("height"))
            return [w, h]
        except (TypeError, ValueError):
            pass
    if isinstance(raw, str) and raw.strip():
        return clip_head_tail(raw.strip(), int(ART_MANIFEST_FIELD_CHARS))
    try:
        w = int(entry.get("width"))
        h = int(entry.get("height"))
        return [w, h]
    except (TypeError, ValueError):
        return None


def _art_binds_summary(entry: Dict[str, Any]) -> str:
    fragments: List[str] = []
    binds = entry.get("binds")
    if isinstance(binds, dict):
        if binds.get("state_id") is not None:
            if binds.get("value") is not None:
                fragments.append(f"state:{binds.get('state_id')}={binds.get('value')}")
            elif isinstance(binds.get("state_range"), dict):
                sr = binds["state_range"]
                fragments.append(
                    f"range:{sr.get('state_id') or binds.get('state_id')}:"
                    f"{sr.get('min')}~{sr.get('max')}"
                )
            else:
                fragments.append(f"state:{binds.get('state_id')}")
        if binds.get("state_range") is not None and not any(
            f.startswith("range:") for f in fragments
        ):
            sr = binds.get("state_range")
            if isinstance(sr, dict):
                fragments.append(
                    f"range:{sr.get('state_id') or binds.get('state_id')}:"
                    f"{sr.get('min')}~{sr.get('max')}"
                )
        trigger = binds.get("event_trigger")
        if isinstance(trigger, dict) and trigger.get("event_id"):
            fragments.append(f"evt:{trigger.get('event_id')}")
        elif isinstance(trigger, str) and trigger.strip():
            fragments.append(f"evt:{trigger.strip()}")
        elif binds.get("event_id"):
            fragments.append(f"evt:{binds.get('event_id')}")
    when = entry.get("when")
    if isinstance(when, dict):
        cond = when.get("state_condition")
        if isinstance(cond, dict) and cond.get("state_id") is not None:
            values = cond.get("values")
            if isinstance(values, (list, tuple)):
                fragments.append(f"when:{cond.get('state_id')}~{','.join(str(v) for v in values[:4])}")
            else:
                fragments.append(f"when:{cond.get('state_id')}")
        trigger = when.get("event_trigger")
        if isinstance(trigger, dict) and trigger.get("event_id"):
            fragments.append(f"when:evt={trigger.get('event_id')}")
    if not fragments:
        for key in ("state", "state_id", "variant"):
            if entry.get(key) not in (None, ""):
                fragments.append(f"{key}:{entry.get(key)}")
                break
    text = ";".join(fragments) if fragments else "unbound"
    return clip_head_tail(text, int(ART_MANIFEST_BINDS_CHARS))


def build_art_manifest_compact(art_data: Any) -> str:
    """Build a compact, complete per-asset manifest for INTEG-RUNTIME context.

    Each row carries ``{id, file, role, layer, lifecycle, size_px, binds_summary}``
    so the runtime integrator can bind every asset by role/layer/lifecycle
    without the generic 2-sample JSON truncation.
    """
    items = _art_manifest_items(art_data)
    max_entries = int(ART_MANIFEST_COMPACT_MAX_ENTRIES)
    budget = int(ART_MANIFEST_COMPACT_CHARS)
    field_limit = int(ART_MANIFEST_FIELD_CHARS)
    rows: List[Dict[str, Any]] = []
    for idx, entry in enumerate(items[:max_entries]):
        entry_id = str(
            entry.get("id")
            or entry.get("asset_id")
            or entry.get("name")
            or entry.get("key")
            or f"asset-{idx + 1}"
        ).strip()
        file_rel = str(
            entry.get("file")
            or entry.get("path")
            or entry.get("src")
            or entry.get("output")
            or ""
        ).strip()
        role = str(
            entry.get("role")
            or entry.get("kind")
            or entry.get("category")
            or entry.get("type")
            or "prop_sprite"
        ).strip()
        rows.append(
            {
                "id": clip_head_tail(entry_id, field_limit),
                "file": clip_head_tail(file_rel, field_limit),
                "role": clip_head_tail(role, field_limit),
                "layer": clip_head_tail(_art_entry_layer(role, entry), field_limit),
                "lifecycle": clip_head_tail(_art_entry_lifecycle(role, entry), field_limit),
                "size_px": _art_entry_size_px(entry),
                "binds_summary": _art_binds_summary(entry),
            }
        )
    header = f"[art_manifest_compact 结构摘要 v1] total={len(items)} shown={len(rows)}"
    rendered: List[str] = []
    used = len(header) + 4
    for row in rows:
        row_json = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        extra = len(row_json) + (1 if rendered else 0)
        if rendered and used + extra > budget:
            break
        rendered.append(row_json)
        used += extra
    omitted = len(items) - len(rendered)
    text = header + " [" + ",".join(rendered) + "]"
    if omitted > 0:
        text += f" …(+{omitted} more)"
    if len(text) > budget:
        text = clip_head_tail(text, budget)
    return text


def _is_art_manifest_rel(rel: str) -> bool:
    clean = str(rel or "").replace("\\", "/").rstrip("/")
    return clean.rsplit("/", 1)[-1].lower() in _ART_MANIFEST_BASENAMES


def _reference_excerpt_for(rel: str, text: str, cap: int) -> str:
    if _is_art_manifest_rel(rel):
        parsed: Any = None
        try:
            if rel.lower().endswith(".json"):
                parsed = json.loads(text)
            else:
                parsed = yaml.safe_load(text)
        except Exception:
            parsed = None
        if parsed is not None:
            return build_art_manifest_compact(parsed)
    return _reference_excerpt(rel, text, cap)


def _reference_excerpt(rel: str, text: str, cap: int) -> str:
    """单文件摘录：JSON 给结构摘要文本，其余给原文截断。"""
    if rel.endswith(".json"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            summary = json.dumps(
                _summarize_json(parsed), ensure_ascii=False, separators=(",", ":"))
            return ("[JSON 结构摘要：键/计数/条目形状/样本；全量数据运行时 fetch] "
                    + summary[:min(cap, _JSON_SUMMARY_CAP)])
    return text[:cap]


def collect_reference(
    repo: Optional[Path], head: Optional[str] = None, engine: Any = None,
) -> Dict[str, Any]:
    """从总工程 head 工作树摘录联调相关文件（只读，带截断标记）。

    生产者默认看不到总工程现有文件；联调必须对齐现有入口/模块接口与
    系统声明/generated 形状，故在生产上下文注入摘录。写域原文与只读
    JSON 消费面预算解耦：写域原文（HTML: main.js/index.html/四 modules/
    gdd-m01/tests；Godot: project.godot/scenes/scripts/src/main.gd/
    tests）最多占 ``_WRITE_DOMAIN_CAP``；全部只读 JSON 契约/索引
    （*_system.json / generated/*.json / module_binding.json）独立保底
    ``_READONLY_JSON_CAP`` 并逐个生成 ``_summarize_json`` 紧凑结构摘要，
    无论写域旧代码多大都不会被饿死为 0 字符；只读平台源码保留余量。
    总输出严格 <= ``_TOTAL_CAP``。repo 不存在时返回空清单并注明，生产
    提示已要求按契约形状通用处理。
    """
    godot = engine_family(engine) == "godot"
    reference_fixed = (
        ["game/project.godot", "game/src/main.gd"] if godot else list(_REFERENCE_FIXED))
    reference_write_dirs = (
        ("game/scenes/", "game/scripts/", "game/tests/integration/")
        if godot else _REFERENCE_WRITE_DIRS)
    files: List[Dict[str, Any]] = []
    if repo is not None and Path(repo).is_dir():
        root = Path(repo)
        write_rels: List[str] = []
        seen = set()

        def add_write(rel: str) -> None:
            if rel not in seen and (root / rel).is_file():
                seen.add(rel)
                write_rels.append(rel)

        for rel in reference_fixed:
            add_write(rel)
        for write_dir in reference_write_dirs:
            base = root / write_dir
            if base.is_dir():
                for path in sorted(p for p in base.rglob("*") if p.is_file()):
                    rel = path.relative_to(root).as_posix()
                    if rel.endswith("/module_binding.json"):
                        continue  # 受管禁写文件，只进 JSON 摘要面
                    add_write(rel)
        if not godot:
            modules_root = root / "game" / "src" / "modules"
            if modules_root.is_dir():
                for sub in sorted(p for p in modules_root.iterdir() if p.is_dir()):
                    for path in sorted(p for p in sub.rglob("*") if p.is_file()):
                        rel = path.relative_to(root).as_posix()
                        if rel.endswith("/module_binding.json"):
                            continue
                        add_write(rel)
        write_domain = list(write_rels)
        readonly_json_rels: List[str] = []
        readonly_source_rels: List[str] = []

        def add_readonly(rel: str) -> None:
            norm = str(rel).replace("\\", "/")
            if norm in seen or not (root / norm).is_file():
                return
            seen.add(norm)
            if norm.lower().endswith(".json") or _is_art_manifest_rel(norm):
                readonly_json_rels.append(norm)
            else:
                readonly_source_rels.append(norm)

        add_readonly("game/package.json")
        # 只读平台规则运行时契约原文（非写域，殿后不挤占写域预算），避免生产者臆造
        # canonInput(actionObj) / result.events / step() 跑 tick 等接口错配。
        add_readonly(
            "game/tools/rule_runtime.gd" if godot else "game/src/platform/rule_runtime.mjs")
        if not godot:
            # 只读契约注册表 / replay 测试 / 平台媒体运行时源码（存在才摘录）：
            # 联调 AI 必须看到真实导出签名，避免猜错 contract_registry 与媒体 API。
            add_readonly("game/src/contracts/contract_registry.js")
            add_readonly("game/tests/replay.test.mjs")
            add_readonly("game/src/platform/html5_media_runtime.mjs")
        for pattern in _REFERENCE_GLOBS:
            for path in sorted(root.glob(pattern)):
                if path.is_file():
                    add_readonly(path.relative_to(root).as_posix())

        def _read(rel: str) -> Optional[str]:
            try:
                return (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None

        # 1) 写域原文：入口文件优先保留完整原文，其余写域文件均分写域预算。
        write_texts = []
        for rel in write_domain:
            text = _read(rel)
            if text is not None:
                write_texts.append((rel, text))
        write_used = 0
        if write_texts:
            fixed_set = set(reference_fixed)
            priority = [(rel, text) for rel, text in write_texts if rel in fixed_set]
            others = [(rel, text) for rel, text in write_texts if rel not in fixed_set]
            write_caps: Dict[str, int] = {}
            other_floor = sum(min(len(text), 600) for _, text in others)
            remaining_write = _WRITE_DOMAIN_CAP
            for idx, (rel, text) in enumerate(priority):
                later_floor = other_floor + sum(
                    min(len(t), 600) for _, t in priority[idx + 1:]
                )
                available = max(0, remaining_write - later_floor)
                cap = min(len(text), _PER_FILE_CAP, available)
                write_caps[rel] = cap
                remaining_write -= cap
            if others:
                other_caps = _allocate_excerpt_caps(
                    [min(len(text), _PER_FILE_CAP) for _, text in others],
                    max(0, remaining_write),
                )
                for (rel, _text), cap in zip(others, other_caps):
                    write_caps[rel] = cap
            for rel, text in write_texts:
                cap = int(write_caps.get(rel, 0))
                if not text or cap <= 0:
                    continue
                excerpt = text[:cap]
                entry: Dict[str, Any] = {"path": rel, "text_excerpt": excerpt}
                entry["write_domain"] = True
                if len(excerpt) < len(text):
                    entry["truncated"] = True
                    entry["text_chars"] = len(text)
                files.append(entry)
                write_used += len(excerpt)

        # 2) 只读 JSON 消费面：独立保底预算 + 强制结构摘要，逐个非空。
        json_entries = []
        for rel in readonly_json_rels:
            text = _read(rel)
            if text is None:
                continue
            if _is_art_manifest_rel(rel):
                summary = _reference_excerpt_for(
                    rel, text, int(ART_MANIFEST_COMPACT_CHARS)
                )
            else:
                summary = _reference_excerpt(rel, text, _JSON_SUMMARY_CAP)
            json_entries.append((rel, text, summary))
        json_used = 0
        if json_entries:
            json_pool = min(
                _READONLY_JSON_CAP, sum(len(summary) for _, _, summary in json_entries)
            )
            remaining_pool = json_pool
            art_caps: Dict[str, int] = {}
            for rel, _text, summary in json_entries:
                if not _is_art_manifest_rel(rel):
                    continue
                desired = min(len(summary), int(ART_MANIFEST_COMPACT_CHARS))
                cap = min(desired, remaining_pool)
                art_caps[rel] = cap
                remaining_pool -= cap
            other_entries = [
                (rel, text, summary)
                for rel, text, summary in json_entries
                if rel not in art_caps
            ]
            other_caps = _allocate_excerpt_caps(
                [len(summary) for _, _, summary in other_entries], remaining_pool
            )
            other_cap_map = {
                rel: cap for (rel, _text, _summary), cap in zip(other_entries, other_caps)
            }
            for rel, text, summary in json_entries:
                cap = art_caps.get(rel, other_cap_map.get(rel, 0))
                if cap <= 0:
                    continue
                if len(summary) <= cap:
                    excerpt = summary
                else:
                    marker = _READONLY_JSON_TRUNCATION_MARKER
                    if cap > len(marker):
                        excerpt = summary[: cap - len(marker)] + marker
                    else:
                        excerpt = summary[:cap]
                entry = {"path": rel, "text_excerpt": excerpt}
                if len(excerpt) < len(text):
                    entry["truncated"] = True
                    entry["text_chars"] = len(text)
                files.append(entry)
                json_used += len(excerpt)

        # 3) 只读平台源码（如 rule_runtime）：使用剩余预算，至少保留保底余量。
        source_entries = []
        for rel in readonly_source_rels:
            text = _read(rel)
            if text is not None:
                source_entries.append((rel, text))
        if source_entries:
            remaining_total = max(0, _TOTAL_CAP - write_used - json_used)
            source_caps = _allocate_excerpt_caps(
                [min(len(text), _PER_FILE_CAP) for _, text in source_entries],
                remaining_total,
            )
            for (rel, text), cap in zip(source_entries, source_caps):
                if not text or cap <= 0:
                    continue
                excerpt = text[:cap]
                entry = {"path": rel, "text_excerpt": excerpt}
                if len(excerpt) < len(text):
                    entry["truncated"] = True
                    entry["text_chars"] = len(text)
                files.append(entry)
    return {
        "source": "total_project_head",
        "head_commit": head,
        "note": ("只读摘录：联调写域文件（write_domain=true）为当前 head "
                 "原文，未标 truncated 即完整——改版在上一版基础上最小"
                 "修改、未提及文件逐字保留（增量返工时由平台自动保留合并）；"
                 "只读 JSON 为结构摘要，"
                 "写域外禁止改写。"),
        "files": files,
    }


#: 内嵌自造声明定义模式（只扫集成测试文件）：声明形状为
#: {transitions: [{id, on_input|on_event, guard, effects}]}，测试里出现
#: transitions/on_input/on_event 的定义式写法（对象键/JSON 字符串键/
#: 赋值改写/push 追加）即自造声明，与真实 *_system.json 语义脱钩
#: （试样涨阶假声明即此形态）。只读引用真实声明不断言误伤：
#: sys001.transitions.find(t => t.on_input === ...) 不匹配（无键冒号、
#: === 非赋值）；transitions: sys001.transitions 透传不匹配（值非字面量）。
_EMBEDDED_DECLARATION_PATTERNS = (
    (re.compile(r"""(?:^|[{,\n])\s*["']?transitions["']?\s*:\s*[\[{]""",
                re.MULTILINE), "transitions"),
    (re.compile(r"""(?:\b(?:const|let|var)\s+transitions|\.transitions)"""
                r"""\s*=\s*[\[{]"""), "transitions"),
    (re.compile(r"""\btransitions\s*\.\s*(?:push|splice|unshift)\s*\("""),
     "transitions.push/splice/unshift"),
    (re.compile(r"""(?:^|[{,\n])\s*["']?on_(?:input|event)["']?\s*:""",
                re.MULTILINE), "on_input/on_event"),
    (re.compile(r"""\.on_(?:input|event)\s*=(?![=>])"""), "on_input/on_event"),
    (re.compile(r"""\[\s*["'](?:transitions|on_input|on_event)["']\s*\]"""
                r"""\s*=(?![=>])"""), "transitions/on_input/on_event"),
)


#: finish 别名静态门（Godot）：运行时 .gd（集成测试不算处理）须出现
#: "finish" 字面量分支；有 SYS 声明时禁止直写终局状态绕 transitions。
#: 静态门只查处理存在/直写作弊，不证明序列真达 won——那仍由真实入口
#: 运行门（godot_cases finish->won 实跑）判定，静态通过不误放行发布。
_FINISH_LITERAL = re.compile(r"""["']finish["']""")
_DIRECT_WON_PATTERNS = (
    re.compile(r"""\bse_state\s*(?::\s*[A-Za-z_]\w*)?\s*=(?!=)\s*["']won["']"""),
    re.compile(r"""\[\s*["']ST_GAME_STATE["']\s*\]\s*=(?!=)\s*["']won["']"""),
    re.compile(r"""\.ST_GAME_STATE\s*=(?!=)\s*["']won["']"""),
)


def _loads_real_declaration(text: str, rel: str) -> bool:
    """集成测试是否加载真实声明原文件：文件名逐字出现 + 加载机制。

    合法形态：import ... from '.../<req>_system.json'（含动态 import /
    createRequire require），或 fs readFileSync/readFile + JSON.parse
    （路径可为相对字符串、new URL(..., import.meta.url)、path.join 拼接，
    文件名须逐字出现以便静态核对，提示已要求写全）。
    """
    filename = rel.rsplit("/", 1)[-1]
    if filename not in text:
        return False
    if re.search(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*["'][^"']*"""
                 + re.escape(filename), text):
        return True
    if re.search(r"\b(?:readFileSync|readFile)\s*\(", text) and "JSON.parse" in text:
        return True
    # GDScript: FileAccess.get_file_as_string / open + JSON.parse_string，
    # 或 load/preload 资源路径逐字含声明文件名。
    if re.search(r"\bFileAccess\b", text) and (
            "JSON.parse_string" in text or "JSON.new" in text):
        return True
    return bool(re.search(r"""\b(?:load|preload)\s*\(\s*["'][^"']*"""
                          + re.escape(filename), text))


def _normalize_rel_path(path: Any) -> str:
    return str(path or "").replace("\\", "/").lstrip("./")


def existing_system_declarations(root: Any) -> Optional[List[str]]:
    """总工程/候选合流树中真实存在的系统声明清单；清单不可知返回 None。

    root 必须是总工程 head 工作树或「总工程 + 候选」合流树（total_verify
    的 candidate worktree、service 的总合流 repo、L2 QA 的候选工作区），
    不能是联调候选包本身——联调写域禁写 *_system.json，候选包清单里永远
    没有已合流声明，按它过滤会把加载门整门放行。root 不存在或不像总工程
    树（无 game/）时返回 None，调用方据此保持旧口径（推导清单全要求，
    fail-closed），不得把「不知道」当「不存在」。
    """
    if root is None:
        return None
    base = Path(root)
    if not base.is_dir() or not (base / "game").is_dir():
        return None
    return sorted(
        path.relative_to(base).as_posix()
        for path in base.glob("game/src/systems/*/*_system.json")
        if path.is_file()
    )


def existing_system_declaration_texts(root: Any) -> Dict[str, str]:
    """读取总工程/候选合流树中真实存在的 *_system.json 原文映射，供 real-entry/v1 终局派生校验使用。"""
    if root is None:
        return {}
    base = Path(root)
    if not base.is_dir() or not (base / "game").is_dir():
        return {}
    texts: Dict[str, str] = {}
    for path in sorted(base.glob("game/src/systems/*/*_system.json")):
        if not path.is_file():
            continue
        try:
            texts[path.relative_to(base).as_posix()] = path.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            continue
    return texts


def filter_existing_declarations(
    declarations: Sequence[str],
    existing_paths: Optional[Iterable[str]],
) -> Tuple[List[str], List[str]]:
    """按真实存在清单过滤推导声明，返回 (须加载, 不存在而豁免)。

    existing_paths=None 表示存在清单不可知：不豁免任何声明（旧口径）。
    豁免项必须留痕：本函数记 warning 日志，调用方另应把豁免清单写进
    检查 evidence（static_violations 的 warnings 出参即为此设）。
    只过滤不扩张：存在但不在推导清单内的声明不新增加载要求。
    """
    derived = [str(path) for path in declarations]
    if existing_paths is None:
        return derived, []
    existing = {_normalize_rel_path(path) for path in existing_paths}
    kept = [path for path in derived if _normalize_rel_path(path) in existing]
    missing = [path for path in derived if _normalize_rel_path(path) not in existing]
    for rel in missing:
        logger.warning(
            "系统声明 %s 在总工程中不存在（handoff 有该 SYS 需求但无生产"
            "任务/声明文件未合流），联调加载门不要求加载该声明", rel)
    return kept, missing


def system_declarations_for(
    session: Any = None,
    bundle: Any = None,
    existing_paths: Optional[Iterable[str]] = None,
) -> List[str]:
    """Derive the runtime-consumed SYS declaration paths from the real handoff.

    The original validation only knew a fixed pair of declaration names.
    Callers with session/bundle pass the derived list so
    the same static gate works for any project's SYS requirements.

    existing_paths 给出时（总工程真实存在的 *_system.json 清单，见
    existing_system_declarations）只保留真实存在的声明：handoff 有 SYS
    需求但声明文件从未生产/合流时，要求联调测试加载不存在的文件会让
    INTEG 永远无法通过。被过滤的
    声明记 warning 日志留痕；existing_paths=None 保持旧口径全要求。
    """
    req_ids: List[str] = []
    sys_reqs = getattr(bundle, "system_requirements", None) if bundle is not None else None
    deliverables = getattr(sys_reqs, "stage_deliverables", None) if sys_reqs is not None else None
    if deliverables:
        req_ids = [str(item.req_id) for item in deliverables if getattr(item, "req_id", None)]
    # bundle 明确给出 system_requirements（含空清单=无 SYS）时以它为准，
    # 不再回退 session 猜测，避免无 SYS 项目被要求加载不存在的声明。
    if not req_ids and sys_reqs is None and session is not None:
        tasks = getattr(session, "tasks", {}) or {}
        req_ids = [
            str(getattr(task, "req_id"))
            for task in tasks.values()
            if getattr(task, "kind", None) == TaskKind.SYS and getattr(task, "req_id", None)
        ]
        if not req_ids:
            states = getattr(getattr(session, "state_events", None), "states", None) or []
            req_ids = [str(getattr(state, "owner_req")) for state in states if getattr(state, "owner_req", None)]
    derived = [
        f"game/src/systems/{rid.lower()}/{rid.lower()}_system.json"
        for rid in sorted(set(req_ids))
    ]
    kept, _missing = filter_existing_declarations(derived, existing_paths)
    return kept


def _runtime_core_texts(file_list: List[Dict[str, Any]], *, godot: bool) -> List[tuple]:
    """候选里带全文的联调运行时核心文件（不含集成测试）。"""
    core: List[tuple] = []
    for entry in file_list:
        path = str(entry.get("path") or "")
        text = entry.get("text")
        if not isinstance(text, str):
            continue
        if "/tests/" in f"/{path}":
            continue
        if godot:
            if path == "game/src/main.gd" or (
                path.startswith("game/scripts/") and path.endswith(".gd")
            ):
                core.append((path, text))
        else:
            if path == "game/src/main.js" or (
                path.startswith("game/src/modules/")
                and path.endswith((".js", ".mjs", ".ts", ".tsx"))
            ):
                core.append((path, text))
    return core


def _rule_runtime_violations(
    file_list: List[Dict[str, Any]],
    declarations: Sequence[str],
    *,
    godot: bool,
) -> List[str]:
    """有 SYS 声明且候选含运行时核心时，必须引用平台共享 rule_runtime。"""
    if not declarations:
        return []
    core = _runtime_core_texts(file_list, godot=godot)
    if not core:
        return []
    combined = "\n".join(text for _, text in core)
    # 文件名出现在注释或普通字符串中不能证明已装配共享运行时。
    if godot:
        combined = re.sub(r"(?m)#.*$", "", combined)
        shared_import = r"""\bpreload\s*\(\s*['"]res://tools/rule_runtime\.gd['"]\s*\)"""
    else:
        combined = re.sub(r"(?m)//.*$|/\*[\s\S]*?\*/", "", combined)
        shared_import = (r"""\bimport\s*(?:\(\s*|[^;'"]*?\bfrom\s*)"""
                         r"""['"](?:\.\.?/)+platform/rule_runtime\.mjs['"]""")
    if re.search(shared_import, combined):
        if godot:
            # Godot 4 中 res://tools/rule_runtime.gd 的 create_runtime 是实例方法，
            # 直接在 preload 常量上调用 RuleRuntime.create_runtime(...) 会触发硬 Parse Error。
            bad_calls: List[str] = []
            for entry in file_list:
                fpath = str(entry.get("path") or "")
                ftext = entry.get("text")
                if not fpath.endswith(".gd") or not isinstance(ftext, str):
                    continue
                stripped = re.sub(r"(?m)#.*$", "", ftext)
                aliases = re.findall(
                    r"""\b(?:const|var)\s+([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*preload\s*\(\s*['"]res://tools/rule_runtime\.gd['"]\s*\)""",
                    stripped,
                )
                for alias in aliases:
                    if re.search(rf"\b{re.escape(alias)}\s*\.\s*create_runtime\s*\(", stripped):
                        bad_calls.append(
                            f"{fpath} 直接调用了非静态方法 {alias}.create_runtime(...)，"
                            f"必须先实例化改为 {alias}.new().create_runtime(...)"
                        )
            if bad_calls:
                return bad_calls
        return []
    # 只有真正在代码里自行实现规则/算子求值（且未引用共享运行时）才判违规；
    # 纯装配/空桩（历史夹具）不误报，由其它验收门判定实现是否落地。
    if not re.search(
        r"when_state|whenState|applyTransitions|transitionMatches|matchWhenState|"
        r"evalTransitions|whenStateConditionMatches",
        combined,
    ):
        return []
    shared = (
        "res://tools/rule_runtime.gd（preload 后 create_runtime/step）"
        if godot
        else "game/src/platform/rule_runtime.mjs（import createRuntime 后 init/step）"
    )
    return [
        "联调运行时代码未引用平台共享规则运行时 "
        + shared
        + "：禁止手写 when_state 算子匹配器或另一套求值（涉及 "
        + "、".join(path for path, _ in core)
        + "）"
    ]


def _entry_contract_violations(
    file_list: List[Dict[str, Any]],
    *,
    godot: bool,
    existing_declaration_texts: Optional[Mapping[str, str]] = None,
    initial_state: Optional[str] = None,
) -> List[str]:
    """联调候选含入口文件全文时前移执行 real-entry/v1 严格静态预检。"""
    texts = {
        str(entry.get("path") or ""): str(entry.get("text"))
        for entry in file_list
        if isinstance(entry.get("text"), str) and entry.get("path")
    }
    if existing_declaration_texts:
        # 注入总工程已合入的 *_system.json 原文：联调写域禁写 *_system.json，
        # 若不带入已合入声明，check_godot_entry_contract 对 ST_GAME_STATE 派生终局永远缺声明证据。
        for rel, content in existing_declaration_texts.items():
            if rel and isinstance(content, str) and rel not in texts:
                texts[str(rel)] = content
    if godot:
        if "game/src/main.gd" not in texts:
            return []
        errors = check_godot_entry_contract(
            texts, strict_exact_state=True, strict_anti_cheat=True,
            initial_state=initial_state,
        )
    else:
        if "game/index.html" not in texts:
            return []
        errors = check_html_entry_contract(
            texts, strict_exact_state=True, strict_anti_cheat=True,
            initial_state=initial_state,
        )
    return [f"真实入口契约 real-entry/v1 违规: {err}" for err in errors]


def static_violations(
    files: Iterable[Dict[str, Any]],
    *,
    system_declarations: Optional[Sequence[str]] = None,
    engine: Any = None,
    existing_paths: Optional[Iterable[str]] = None,
    existing_declaration_texts: Optional[Mapping[str, str]] = None,
    warnings: Optional[List[str]] = None,
    session: Any = None,
    bundle: Any = None,
) -> List[str]:
    """确定性静态门：必备文件（含集成测试）、骨架残留、入口引用、写域，
    以及集成测试假声明门（禁内嵌 transitions/on_input/on_event 定义、
    runtime_integration 必须加载本项目真实 *_system.json）。

    files: [{path, text}]（text 可缺省，此时只查路径面）。生产侧
    （service INTEG.RUNTIME.STATIC.v1，审校前）与总合流侧（total_verify
    E8_INTEG_RUNTIME_STATIC，落盘后）共用：任一必备文件缺失即整包拒绝，
    改版漏交测试文件不再靠审校模型放行与否；内嵌假声明/未加载真实声明
    同样整包拒绝并点名文件，不靠审校模型自觉（假声明曾被反复复制）。

    engine 决定写域/必备文件/入口检查（godot: project.godot/main.tscn/
    main.gd；html 原样）。system_declarations 传空列表表示本项目无 SYS：
    不要求加载任何声明（但仍禁内嵌自造声明）；传 None 且未提供
    session/bundle 时同样视为未推导到 SYS 声明（不要求加载任何声明），
    真实调用方应传推导结果。

    existing_paths 是总工程/合流树中真实存在的 *_system.json 清单
    （existing_system_declarations 产出）：推导声明不在清单内 = 该 SYS
    声明从未生产/合流，不要求加载（否则 INTEG 永远无法通过），但豁免
    必须留痕——写入 warnings 出参（调用方落检查 evidence）并记日志，
    不得静默。existing_paths=None（清单不可知）不豁免任何声明。
    注意 files 是联调候选包、禁写 *_system.json，绝不能拿 files 清单
    当 existing_paths（会整门误放行）；声明真实存在但未加载仍整包拒绝。
    """
    violations: List[str] = []
    if system_declarations is not None:
        declarations = [str(path) for path in system_declarations]
    elif session is not None or bundle is not None:
        declarations = system_declarations_for(session, bundle, existing_paths=existing_paths)
    else:
        declarations = []
    declarations, missing_declarations = filter_existing_declarations(
        declarations, existing_paths)
    if missing_declarations and warnings is not None:
        warnings.extend(
            f"系统声明 {rel} 在总工程中不存在（无生产任务/未合流），"
            "联调加载门豁免加载该声明"
            for rel in missing_declarations)
    scope = runtime_write_scope(engine, bundle=bundle, session=session)
    required_files = required_files_for(engine)
    required_tests = required_test_files_for(engine)
    godot = engine_family(engine) == "godot"
    file_list = list(files)
    paths = [str(f.get("path") or "") for f in file_list]
    for rel in required_files:
        if rel not in paths:
            if rel in required_tests:
                violations.append(
                    f"联调包缺少必备集成测试文件 {rel}"
                    "（静态门按平台合并后的整包校验，缺必备文件整包拒绝）")
            else:
                violations.append(f"联调包缺少必备文件 {rel}")
    for entry in file_list:
        path = str(entry.get("path") or "")
        if path and not is_path_allowed(path, scope):
            violations.append(f"联调产物超出写域: {path}")
        # 写域目录（game/src/modules/）内仍禁写受管文件：module_binding 由合流器
        # 确定性再生，系统声明/generated 只消费不改写。
        if is_runtime_managed_forbidden(path):
            violations.append(f"联调产物禁写受管文件: {path}")
        text = entry.get("text")
        if not isinstance(text, str):
            continue
        residue_text = (
            strip_json_metadata_notes(text)
            if path.lower().endswith(".json")
            else text
        )
        lowered = residue_text.lower()
        for marker in RESIDUE_MARKERS:
            if marker.lower() in lowered:
                violations.append(f"{path} 含骨架残留字样 {marker}")
        if not godot and path == "game/index.html" and "./src/main.js" not in text:
            violations.append("game/index.html 未引用 ./src/main.js")
        if godot and path == "game/project.godot":
            if "config_version=5" not in text:
                violations.append("game/project.godot 缺少 config_version=5")
            if "run/main_scene" not in text or "scenes/main.tscn" not in text:
                violations.append(
                    "game/project.godot 未把 run/main_scene 指向 scenes/main.tscn")
        if godot and path == "game/scenes/main.tscn":
            if "[gd_scene" not in text:
                violations.append("game/scenes/main.tscn 缺少 [gd_scene] 头")
            if "src/main.gd" not in text:
                violations.append("game/scenes/main.tscn 未引用 src/main.gd")
        if path.startswith(INTEGRATION_TEST_DIR):
            embedded = sorted({label for pattern, label
                               in _EMBEDDED_DECLARATION_PATTERNS
                               if pattern.search(text)})
            if embedded:
                if declarations:
                    remedy = "必须加载真实 " + " 与 ".join(declarations) + " 原文件"
                elif missing_declarations:
                    remedy = ("本项目 SYS 声明文件尚未合流（"
                              + " 与 ".join(missing_declarations)
                              + " 不存在），不得编造系统声明")
                else:
                    remedy = "本项目无 SYS，不得编造系统声明"
                violations.append(
                    f"{path} 内嵌自造系统声明定义（{'、'.join(embedded)}）："
                    "集成测试禁止内嵌 transitions/on_input/on_event 声明，"
                    + remedy + "，整包拒绝")
    # 真实声明加载门：runtime_integration 在交付内且有全文时，本项目全部
    # 真实声明都必须被加载（缺文件已由必备文件门点名，不重复报）；无 SYS
    # （declarations 为空）不适用，不要求加载不存在的声明。
    runtime_test_file = required_tests[0] if required_tests else RUNTIME_TEST_FILE
    runtime_text = next(
        (str(f.get("text")) for f in file_list
         if str(f.get("path") or "") == runtime_test_file
         and isinstance(f.get("text"), str)), None)
    if runtime_text is not None:
        for rel in declarations:
            if not _loads_real_declaration(runtime_text, rel):
                violations.append(
                    f"{runtime_test_file} 未加载真实系统声明 {rel}"
                    "（须读原文件并解析：HTML fs read+JSON.parse/import，"
                    "Godot FileAccess+JSON.parse_string）："
                    "集成测试只能用真实声明，禁止内嵌自造 "
                    "transitions/on_input/on_event，整包拒绝")
    # finish 别名门（Godot）：main.gd 全文在交付内时，运行时 .gd 必须有
    # finish 处理分支（集成测试里调用 se_drive("finish") 不算处理）；
    # main.gd 缺失/无全文时不猜（必备文件门与真实入口运行门兜底拒绝）。
    # 有真实 SYS 声明时另查直写 won 作弊：终局只能由 transitions 产生。
    if godot:
        main_text = next(
            (str(f.get("text")) for f in file_list
             if str(f.get("path") or "") == "game/src/main.gd"
             and isinstance(f.get("text"), str)), None)
        if main_text is not None:
            runtime_gd = [
                (str(f.get("path") or ""), str(f.get("text")))
                for f in file_list
                if str(f.get("path") or "").endswith(".gd")
                and not str(f.get("path") or "").startswith(INTEGRATION_TEST_DIR)
                and isinstance(f.get("text"), str)]
            if not any(_FINISH_LITERAL.search(text) for _path, text in runtime_gd):
                violations.append(
                    "game/src/main.gd 的 se_drive 未处理 action=\"finish\""
                    "（运行时 .gd 无 finish 分支）：发布门固定以 finish 驱动"
                    "期望 playing->won，须按 SYS 声明模拟真实输入序列"
                    "（如 press 多次达阈值再 release）经 transitions 到达 "
                    "won，整包拒绝")
            if declarations:
                for path, text in runtime_gd:
                    if any(pattern.search(text)
                           for pattern in _DIRECT_WON_PATTERNS):
                        violations.append(
                            f"{path} 直接写终局状态 won（se_state/ST_GAME_STATE"
                            " 直赋）：有 SYS 声明时终局只能由 transitions 的 "
                            "set_state 经真实输入序列产生，禁止 finish 分支"
                            "直写 won 绕玩法，整包拒绝")
    # 平台共享规则运行时引用门（T1）：有 SYS 声明且候选带运行时核心全文时，
    # 必须 import/preload 共享 rule_runtime 执行 transitions，禁止各写一套。
    violations.extend(_rule_runtime_violations(file_list, declarations, godot=godot))
    # 真实入口契约静态预检前移（T3）：候选含入口文件全文时直接拦截缺 testid、
    # 缺终局状态、拼 :后缀、空壳硬写终局等缺陷，不再拖到 QA-FINAL 才暴露。
    from se_contracts.entry_contract import derive_entry_initial_state
    entry_initial_state = derive_entry_initial_state(
        state_events=getattr(session, "state_events", None) if session is not None else None,
        system_declarations=(
            list(existing_declaration_texts.values())
            if existing_declaration_texts else None
        ),
    )
    violations.extend(
        _entry_contract_violations(
            file_list,
            godot=godot,
            existing_declaration_texts=existing_declaration_texts,
            initial_state=entry_initial_state,
        )
    )
    return violations


def plan_extension_added_groups(plan: Any, draft: Any) -> Optional[List[str]]:
    """纯增组扩展判定：draft 相对已发布 plan 只新增组/任务边时返回新增组。

    已发布计划（state5 已派发/合入的组）不得因新增联调组被判「任务图已
    变化」冻结；但任何对既有组条目/任务边/overlays 的改动都不是扩展，
    返回 None 走原有拒绝路径。template 摘要变化本身不算改动（加组必然
    改变模板摘要），既有组条目逐项相等才是判据。
    """
    if not isinstance(plan, dict) or not isinstance(draft, dict):
        return None
    old_groups = plan.get("groups") or {}
    new_groups = draft.get("groups") or {}
    if not old_groups or not set(old_groups) < set(new_groups):
        return None
    if any(old_groups[gid] != new_groups[gid] for gid in old_groups):
        return None
    old_edges = plan.get("task_edges") or {}
    new_edges = draft.get("task_edges") or {}
    if any(old_edges.get(tid) != new_edges.get(tid) for tid in old_edges):
        return None
    if (plan.get("overlays") or {"task": [], "group": []}) != (
            draft.get("overlays") or {"task": [], "group": []}):
        return None
    if bool(plan.get("demo")) != bool(draft.get("demo")):
        return None
    if plan.get("max_items") != draft.get("max_items"):
        return None
    if not set(plan.get("dispatched") or {}) <= set(new_groups):
        return None
    return sorted(set(new_groups) - set(old_groups))


def expected_groups(plan_groups: Iterable[str]) -> List[str]:
    """收尾清单：计划全部组（联调组在内），保持计划顺序、去重。"""
    seen: List[str] = []
    for gid in plan_groups:
        if gid not in seen:
            seen.append(gid)
    return seen

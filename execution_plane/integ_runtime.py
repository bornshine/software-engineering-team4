"""正式运行时联调包（INTEG-RUNTIME）定义：组/任务/写域/提示/上下文注入。

背景：TECH-001 骨架的 main.js 是占位接线，SYS-001/SYS-002 系统声明与
叙事/美术/音频 generated 索引从未真正接入运行时，QA-FINAL 因此打回
「运行时未联调」。既有 INTEG-GDD-M01/M02 只是控制面接收边界（写域只有
modules/<gdd>/ 与 tests/integration/<gdd>/），没有生产组能改运行时入口。

本模块把联调做成正式任务包：TG-INTEG-RUNTIME 组 + INTEG-RUNTIME 任务
（system 工种），走与其它组完全相同的 生产 -> 审校 -> 候选 -> 总合流
通道。任务 kind=SYS、req_id=None、gdd_ref=None：
- kind=SYS 使其归 system 工种（生产/审校/升级档都复用程序线）；
- req_id=None 使 L1 不跑不存在的 SYS 场景回放、上下文不冒充某条 SYS 需求；
- gdd_ref=None 使总合流不重写 module_binding、不跑 INTEG-<module> L1
  （那两个控制面节点保持原样），generated 索引照常由合流器再生。

写域精确到文件：运行时入口与四个运行时模块文件 + gdd-m01 模块目录 +
集成测试目录。系统声明（*_system.json）、generated 索引、module_binding
与 contracts 明确禁写——联调只消费它们，不改它们。
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from se_contracts.schemas import TaskKind, TaskRecord
from se_contracts.write_scope import is_path_allowed

GROUP_ID = "TG-INTEG-RUNTIME"
TASK_ID = "INTEG-RUNTIME"
CHECKPOINT = f"{GROUP_ID}-M1"
TITLE = "运行时联调：系统声明与生成索引接入入口"

#: 精确到文件的写域（目录项以 / 结尾，文件项只允许该文件本身）。
WRITE_SCOPE: List[str] = [
    "game/src/main.js",
    "game/index.html",
    "game/src/modules/input_handler.js",
    "game/src/modules/contract_registry.js",
    "game/src/modules/game_state.js",
    "game/src/modules/renderer.js",
    "game/src/modules/gdd-m01/",
    "game/tests/integration/",
]

#: 禁写面（写域护栏之外的显式声明，提示与静态检查共用）。
FORBIDDEN_PATHS: List[str] = [
    "game/src/systems/",
    "game/src/generated/",
    "game/contracts/",
    "contracts/",
    "game/package.json",
    "game/data/",
    "game/assets/",
]

#: 必备集成测试（精确文件名）：改版是整包替换，漏交即删除上一版测试
#: （2026-12-17 改版包未含 tests/integration/ 任何文件，旧测试被删光、
#: node 门失败）。生产侧与总合流侧静态门共用本清单，缺失整包拒绝，
#: 不靠审校模型自觉（审校曾指出缺测试、第二轮仍放行）。
REQUIRED_TEST_FILES: List[str] = [
    "game/tests/integration/runtime_integration.test.mjs",
    "game/tests/integration/main_dom_smoke.test.mjs",
]

REQUIRED_FILES: List[str] = [
    "game/src/main.js", "game/index.html", *REQUIRED_TEST_FILES,
]

#: 真实系统声明（集成测试唯一合法声明来源）：runtime_integration 必须
#: 加载这两个原文件注入纯核心，禁止在测试里内嵌自造 transitions/
#: on_input/on_event 声明。2026-12-17 实证：内嵌假声明把
#: IN_SPRING_SAMPLE_SAMPLE（T04/T05）写成涨阶，与真实 SYS-001
#: （T04 隐瞒 +1、T07 真品试样破咒归 0 锁定）矛盾，node 门
#: stage 3!==0，且生产模型改版时反复复制旧测试里的假声明——
#: 靠提示自觉挡不住，静态门确定性拒绝。
REAL_SYSTEM_DECLARATIONS: List[str] = [
    "game/src/systems/sys-001/sys-001_system.json",
    "game/src/systems/sys-002/sys-002_system.json",
]

INTEGRATION_TEST_DIR = "game/tests/integration/"
RUNTIME_TEST_FILE = REQUIRED_TEST_FILES[0]

ACCEPTANCE_CRITERIA: List[Dict[str, str]] = [
    {"ac_id": f"{TASK_ID}-AC1", "text": (
        "构建/冒烟不回归：总合流 INTEG.BUILD.SMOKE 实跑通过，"
        "game/index.html 以 script 标签引用 ./src/main.js，现有 build/smoke "
        "脚本断言的骨架事实（契约 ID 声明等）保持等价成立。")},
    {"ac_id": f"{TASK_ID}-AC2", "text": (
        "Node 集成测试闭环：必交付 game/tests/integration/"
        "runtime_integration.test.mjs（可直接 node 运行），构造纯运行时核心"
        "后注入开局事件并喂入输入序列，断言共享状态真实变化且叙事/美术/"
        "音频反馈由 generated 索引解析选出（非空、来自索引条目），失败以"
        "非零退出码结束；改版整包替换漏交该文件即删除旧测试，静态门整包"
        "拒绝。systems 只能用真实声明：该测试须 fs read+JSON.parse（或 "
        "import）加载 game/src/systems/sys-001/sys-001_system.json 与 "
        "game/src/systems/sys-002/sys-002_system.json 原文件，集成测试"
        "文件禁止内嵌 transitions/on_input/on_event 自造声明定义（静态门"
        "整包拒绝并点名）；按真实声明断言 SYS-001 语义（隐瞒涨阶、真品"
        "试样破咒归 0 锁定）与 SYS-002 疑心算术。")},
    {"ac_id": f"{TASK_ID}-AC3", "text": (
        "入口可加载：main.js 顶层 DOM 访问带 typeof document/window 环境"
        "守卫，Node 直接 import 不崩；必交付 game/tests/integration/"
        "main_dom_smoke.test.mjs，带 DOM 桩（document/window/canvas/"
        "fetch）冒烟 import 并初始化不抛错；漏交静态门整包拒绝。")},
    {"ac_id": f"{TASK_ID}-AC4", "text": (
        "无骨架残留：全部产物文件不含 SKELETON、placeholder、占位、TODO、"
        "未实现字样，TECH 占位接线被真实联调逻辑替换。")},
    {"ac_id": f"{TASK_ID}-AC5", "text": (
        "全系统与索引数据驱动接入：全部已合入 SYS 系统声明（SYS-001 与 "
        "SYS-002 都在内）注册进统一 systems 数组并在同一共享状态上推进；"
        "叙事/美术/音频反馈按 generated 索引的 binds/when 通用解析，"
        "不硬编码任何具体 line_id/asset_id/台词文本。")},
    {"ac_id": f"{TASK_ID}-AC6", "text": (
        "输入适配与路径正确：input_handler.poll() 的 [{id, seq}] 经适配层"
        "转换为 {input: id, seq} 再喂 contract_registry.processInput，seq "
        "单调递增且由状态推导；索引 file 路径剥掉 game/ 前缀后相对 "
        "index.html 解析。")},
]

GUIDANCE_NOTE = (
    "INTEG-RUNTIME 正式联调包：把全部已合入 SYS 系统声明与叙事/美术/音频 "
    "generated 索引真正接入运行时入口（main.js 不再是 TECH 骨架占位）。"
    "只消费 *_system.json / generated 索引 / module_binding，禁止改写它们；"
    "反馈选择按索引 binds/when 通用解析，禁止硬编码 line/asset id。"
)

#: 生产提示（精简版：AC/写域要点保留，重复上下文注入已剥——参考摘录改
#: 结构摘要+降上限、审校侧不再重复注入摘录，见 collect_reference 与
#: service 审校组装；精简前 PRODUCE_RULES 2455 字符）。
PRODUCE_RULES = (
    "硬性要求（INTEG-RUNTIME 联调，全部满足）：把已合入的全部系统声明与 "
    "generated 索引接进运行时入口，不再写 SYS 系统。integ_reference 是总工程 "
    "head 只读摘录（JS/HTML 原文、JSON 结构摘要），以它核对接口形状，不臆造"
    "文件/导出名；未覆盖接口按契约与索引形状通用处理。"
    "1. 纯运行时核心：写域内（如 game/src/modules/gdd-m01/）抽零 DOM 核心，"
    "main.js 只做薄装配（取 DOM、fetch、绑事件、渲染）；核心以依赖注入接收 "
    "systems 声明与 generated 数据（浏览器 fetch、Node 测试传对象），浏览器与"
    "集成测试共用同一核心。"
    "2. systems 数组：game/src/systems/ 下每个 *_system.json（SYS-001 与 "
    "SYS-002 都在内）逐个注册进统一 systems 数组，同一共享状态按确定性顺序"
    "推进 inputs 与 inject_event（EVT_*）；初始值取契约/声明默认值，业务规则"
    "由声明 transitions 数据驱动，不在运行时重写 SYS 分支、不改声明本身。"
    "3. generated 反馈：加载 game/src/generated/ 的 narrative/art/audio "
    "索引与 modules_registry，状态/事件变化后按 binds/when 通用解析——"
    "when.state_condition{state_id,values}、when.event_trigger{event_id}、"
    "binds{state_id,value}、binds.event_trigger{event_id} 都兼容（字段缺失跳过"
    "不抛错），选中条目交 renderer；严禁硬编码 line_id/asset_id/台词/资源"
    "文件名，反馈只来自索引条目。"
    "4. 开局注入 EVT_DRINK_RIVER_WATER：经普通事件通道（不直接改 ST_ 字段），"
    "重复初始化/读档不重复注入。"
    "5. 输入适配：input_handler.poll() 的 [{id, seq}] 逐条转 {input: id, seq} "
    "再喂 contract_registry.processInput（形状以摘录为准，禁止原样传 {id,seq}、"
    "禁止改 processInput 契约迁就 poll）；seq 全局单调递增、由共享状态推导"
    "（如 nextSeq），禁止模块级可变计数器。"
    "6. 路径：索引 file 带 game/ 前缀时剥掉该前缀、相对 index.html 解析；"
    "fetch 声明/索引相对 game/ 根，无盘符/绝对路径/../ 逃逸。"
    "7. 去骨架：产物禁止 SKELETON、placeholder、占位、TODO、未实现与常量空桩；"
    "build/smoke 断言的骨架事实（契约 ID、index.html 引 ./src/main.js）保持"
    "等价成立、不回归。"
    "8. 守卫与确定性：顶层访问 document/window/canvas 前加 typeof 守卫，Node "
    "import 全部产物不崩；禁止 Date.now、new Date、Math.random、"
    "performance.now、crypto.randomUUID、localeCompare 字面量，排序用数值 "
    "seq+稳定并列规则。"
    "9. 集成测试（必交付两个精确文件名，缺一静态门整包拒绝）："
    "game/tests/integration/runtime_integration.test.mjs 与 "
    "game/tests/integration/main_dom_smoke.test.mjs，node 可直跑（无第三方包、"
    "禁 jsdom、禁 import.meta patch/globalThis.import 改写模块解析，"
    "不改 package.json）。前者构造纯核心，systems 只能用真实声明：fs "
    "readFileSync+JSON.parse（或 import）加载 "
    "game/src/systems/sys-001/sys-001_system.json 与 "
    "game/src/systems/sys-002/sys-002_system.json 原文件注入（相对测试"
    "文件路径写全、文件名逐字出现），generated 索引数据可注入；两个集成"
    "测试文件都禁止内嵌 transitions/on_input/on_event 自造声明定义"
    "（对象字面量/JSON 字符串/赋值改写都不行，静态门扫描整包拒绝并点名），"
    "后者 fetch 桩对 *_system.json 也须回真实文件内容（fs 读）、不得内嵌"
    "自造声明充当响应。按真实声明断言语义：SYS-001 隐瞒 "
    "IN_CONCEAL_DISGUISE 才涨阶（饮水1->隐瞒2->隐瞒3->再隐瞒暴露），"
    "真品试样 IN_SPRING_SAMPLE_SAMPLE（phase=NIGHT 且 is_genuine=true）"
    "破咒 stage 归 0 且 curseLocked 锁定、绝不涨阶（另开 core 断言）；"
    "SYS-002 疑心算术按声明断言（伪证 20->45->70->95 不暴露、再提交才 "
    "100 暴露）。开局事件后喂至少两步输入，断言共享状态真实变化、叙事/"
    "美术/音频反馈被索引选出（非空、id 来自注入索引）；后者 main.js DOM "
    "桩冒烟（stub document/window/canvas/fetch 后 import+初始化不抛错）；"
    "失败非零退出，不弱化断言、不在测试重写业务。交付是整包替换：改版/返工也必须完整重交"
    "这两个测试文件（连同全部运行时文件），漏交即删除上一版对应文件、整包"
    "被拒，不得只交改动的那一个。"
    "10. 写域：files[].path 全在授权写域内；禁产 *_system.json、"
    "game/src/generated/*、module_binding.json、contracts/、"
    "game/contracts/、game/package.json、game/data/、game/assets/。"
    "11. 改版/返工最小修改（整包重写是回归主因，2026-12-17 多轮实证）："
    "integ_reference 已含当前 head 全部联调写域文件原文（main.js/index.html/"
    "四 modules/gdd-m01 目录含 runtime_core/两集成测试，未标 truncated 即"
    "完整原文）。改版=在上一版原文基础上只改 previous_feedback 点名的问题，"
    "反馈未提及的文件逐字保留原文重交，不得重写/重构/改名/删减断言；点名"
    "文件也只做最小修改、其余部分逐字保留。禁止凭记忆重写 runtime_core 与"
    "集成测试——上一版已通过的断言与行为（如破咒后 stage 归 0、疑心算术）"
    "不得退化；修运行时缺陷时改运行时、不改测试断言迎合缺陷。唯一例外："
    "旧集成测试里的内嵌 transitions/on_input/on_event 自造声明不属逐字"
    "保留范围，必须删除改加载真实 sys-001/sys-002 *_system.json（静态门"
    "整包拒绝），其余断言逐字保留。"
    "输出前逐条自检与 previous_feedback；不返回摘录/省略号/不完整文件。"
)

REVIEW_NOTE = (
    "本任务是 INTEG-RUNTIME 运行时联调包（静态审阅口径）：逐项核对——"
    "全部 SYS 系统声明是否都注册进 systems 数组并在同一共享状态推进；"
    "叙事/美术/音频反馈是否按 generated 索引 binds/when 通用解析且无硬编码 "
    "line_id/asset_id/台词；开局饮水事件是否经事件通道注入；"
    "input_handler.poll() 的 [{id,seq}] 是否适配为 {input:id,seq} 再喂 "
    "processInput 且 seq 单调；资源路径是否剥 game/ 前缀；main.js 是否带 "
    "Node 环境守卫；产物是否无 SKELETON/placeholder/占位/TODO/未实现残留；"
    "game/tests/integration/runtime_integration.test.mjs 与 "
    "main_dom_smoke.test.mjs 是否都在交付清单内（整包替换漏交即删旧测试，"
    "缺一必判 FAIL，不得以运行时文件齐全为由放行）且真实断言输入->状态->"
    "反馈闭环与 DOM 桩冒烟；集成测试是否只用真实声明——"
    "runtime_integration 须加载 game/src/systems/sys-001/"
    "sys-001_system.json 与 sys-002/sys-002_system.json 原文件，任一集成"
    "测试文件内嵌 transitions/on_input/on_event 自造声明定义（把真品试样"
    "写成涨阶之类）必判 FAIL 并点名文件。任一不满足判 FAIL 并指明文件与位置。"
)

SCOPE_OVERRIDE = (
    "【写域覆盖规则，优先级最高，与上文冲突时以本条为准】"
    f"本任务授权写域仅为：{'、'.join(WRITE_SCOPE)}。"
    "返回的每个 files[].path 必须位于上述写域内（文件项只允许该文件本身）；"
    "系统声明 *_system.json、generated 索引、module_binding、contracts、"
    "package.json 等写域外文件一律不要产出，只读取消费。"
)

#: 静态残留扫描（生产侧检查 + 总合流确定性门共用）。
RESIDUE_MARKERS = ("SKELETON", "placeholder", "占位", "TODO", "未实现")


def is_integ_task(task_id: Any) -> bool:
    return str(task_id or "") == TASK_ID


def build_task(production_task_ids: Sequence[str]) -> TaskRecord:
    """联调任务记录：依赖全部生产任务（组级 depends_on 由 plan 推导）。"""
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
        writable_paths=list(WRITE_SCOPE),
        guidance_notes=[GUIDANCE_NOTE],
    )


def group_entry(*, business_milestones: Sequence[str]) -> Dict[str, Any]:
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
                "write_scope": list(WRITE_SCOPE),
                "depends_on": [],
            }
        },
    }


def enrich_context(ctx: Dict[str, Any], session: Any, bundle: Any) -> Dict[str, Any]:
    """给 pack_task_context 的空 SYS 上下文补联调需求/AC/契约面（原地修改）。

    pack_task_context 对 req_id=None 的 SYS 不产 requirement/AC/契约 ID，
    联调生产者/审校/L2 QA 都需要这些面；在此统一注入，三处共用同一口径。
    """
    contract = getattr(session, "state_events", None)
    systems: List[str] = []
    modules: List[str] = []
    try:
        systems = [d.req_id for d in bundle.system_requirements.stage_deliverables]
        modules = [m.gdd_id for m in bundle.gdd_index.modules]
    except Exception:  # 合成 bundle 形状异常时不阻断，提示仍自洽
        pass
    ctx["acceptance_criteria"] = copy.deepcopy(ACCEPTANCE_CRITERIA)
    ctx["requirement"] = {
        "task_id": TASK_ID,
        "title": TITLE,
        # summary 不再复制 GUIDANCE_NOTE（guidance_notes 已带一份，避免重复注入）。
        "summary": TITLE,
        "write_scope": list(WRITE_SCOPE),
        "forbidden_paths": list(FORBIDDEN_PATHS),
        "system_req_ids": systems,
        "gdd_module_ids": modules,
    }
    if contract is not None:
        ctx["state_event_contract"] = {
            "states": [{"id": s.id} for s in contract.states],
            "events": [{"id": e.id} for e in contract.events],
            "inputs": [{"id": i.id, "req_id": i.req_id} for i in contract.inputs],
        }
    out = dict(ctx.get("output_contract") or {})
    out["required_files"] = list(REQUIRED_FILES)
    out["max_files"] = max(int(out.get("max_files") or 0), 16)
    out.pop("transitions_rule", None)
    out["notes"] = (
        "必交付 main.js+index.html+两个集成测试文件（"
        "game/tests/integration/runtime_integration.test.mjs、"
        "main_dom_smoke.test.mjs）；整包替换漏交即删除旧文件、静态门整包"
        "拒绝。集成测试禁止内嵌 transitions/on_input/on_event 自造声明，"
        "runtime_integration 必须加载真实 "
        "game/src/systems/sys-001/sys-001_system.json 与 "
        "sys-002/sys-002_system.json（fs read+JSON.parse 或 import），"
        "违者静态门整包拒绝并点名。核心放写域模块目录。")
    ctx["output_contract"] = out
    notes = list(ctx.get("guidance_notes") or [])
    if GUIDANCE_NOTE not in notes:
        notes.append(GUIDANCE_NOTE)
    ctx["guidance_notes"] = notes
    return ctx


#: 参考摘录：写域文件（原文优先） + 只读消费面（package/系统声明/
#: generated/binding，JSON 结构摘要殿后）。
_REFERENCE_GLOBS = (
    "game/src/systems/*/*_system.json",
    "game/src/generated/*.json",
    "game/src/modules/*/module_binding.json",
)
#: 写域目录项：目录下全部文件进摘录原文（gdd-m01/runtime_core.js 与
#: tests/integration 两测试曾不在摘录/被 8000 上限截断，改版整包重写
#: 凭记忆重产反复回归——2026-12-17 最新版 runtime_integration 破咒后
#: stage 3!==0）。module_binding.json 是合流器受管文件、禁写，只以
#: JSON 摘要出现在只读消费面，不进写域原文清单。
_REFERENCE_WRITE_DIRS = ("game/src/modules/gdd-m01/", "game/tests/integration/")
_REFERENCE_FIXED = [*WRITE_SCOPE[:6]]
#: 参考摘录上限：此前单文件 16000 / 总量 110000 且 JSON 整份注入是联调
#: 生产超时（reasoning 近 10 万字符）主因；精简版单文件 8000/总量 48000
#: 又把 runtime_core（20350 字符）与两集成测试（17203/8745）截断/漏掉，
#: 改版只能凭记忆整包重写、反复退化。现口径：写域文件原文优先全量
#: （当前 head 写域原文合计约 60367 字符），单文件 24000 覆盖最大写域
#: 文件；JSON 仍结构摘要（运行时 fetch 全量、生产者只需形状）且殿后
#: 共用剩余预算，总量 80000 封顶防超时（审校侧摘录正文已剥除）。
_PER_FILE_CAP = 24000
_JSON_SUMMARY_CAP = 6000
_TOTAL_CAP = 80000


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
        summary["sample"] = [_summarize_json(v, depth + 1) for v in value[:2]]
        return summary
    if isinstance(value, str) and len(value) > 160:
        return value[:160] + "…"
    return value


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


def collect_reference(repo: Optional[Path], head: Optional[str] = None) -> Dict[str, Any]:
    """从总工程 head 工作树摘录联调相关文件（只读，带截断标记）。

    生产者默认看不到总工程现有文件；联调必须对齐现有 main.js/模块接口与
    系统声明/generated 形状，故在生产上下文注入摘录。顺序即优先级：
    全部联调写域文件原文在前（main.js/index.html/四 modules/gdd-m01
    目录含 runtime_core/tests/integration 两集成测试，改版最小修改、
    未提及文件逐字保留靠它），只读消费面 JSON 结构摘要殿后共用剩余
    预算——预算紧张时先牺牲摘要，绝不截断写域原文。repo 不存在时返回
    空清单并注明，生产提示已要求按契约形状通用处理。
    """
    files: List[Dict[str, Any]] = []
    total = 0
    if repo is not None and Path(repo).is_dir():
        root = Path(repo)
        rels: List[str] = []
        seen = set()

        def add(rel: str) -> None:
            if rel not in seen and (root / rel).is_file():
                seen.add(rel)
                rels.append(rel)

        for rel in _REFERENCE_FIXED:
            add(rel)
        for write_dir in _REFERENCE_WRITE_DIRS:
            base = root / write_dir
            if base.is_dir():
                for path in sorted(p for p in base.rglob("*") if p.is_file()):
                    rel = path.relative_to(root).as_posix()
                    if rel.endswith("/module_binding.json"):
                        continue  # 受管禁写文件，只进 JSON 摘要面
                    add(rel)
        write_domain = list(rels)
        add("game/package.json")
        for pattern in _REFERENCE_GLOBS:
            for path in sorted(root.glob(pattern)):
                if path.is_file():
                    add(path.relative_to(root).as_posix())
        for rel in rels:
            if total >= _TOTAL_CAP:
                files.append({"path": rel, "omitted": "reference_budget_exhausted"})
                continue
            try:
                text = (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            cap = min(_PER_FILE_CAP, _TOTAL_CAP - total)
            excerpt = _reference_excerpt(rel, text, cap)
            total += len(excerpt)
            entry: Dict[str, Any] = {"path": rel, "text_excerpt": excerpt}
            if rel in write_domain:
                entry["write_domain"] = True
            if len(excerpt) < len(text):
                entry["truncated"] = True
                entry["text_chars"] = len(text)
            files.append(entry)
    return {
        "source": "total_project_head",
        "head_commit": head,
        "note": ("只读摘录：联调写域文件（write_domain=true）为当前 head "
                 "原文，未标 truncated 即完整——改版在上一版基础上最小"
                 "修改、未提及文件逐字保留重交；其余 JSON 为结构摘要，"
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


def _loads_real_declaration(text: str, rel: str) -> bool:
    """集成测试是否加载真实声明原文件：文件名逐字出现 + 加载机制。

    合法形态：import ... from '.../sys-001_system.json'（含动态 import /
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
    return bool(re.search(r"\b(?:readFileSync|readFile)\s*\(", text)
                and "JSON.parse" in text)


def system_declarations_for(session: Any = None, bundle: Any = None) -> List[str]:
    """Derive the runtime-consumed SYS declaration paths from the real handoff.

    The original validation only knew the xiyou fixture's ``sys-001`` /
    ``sys-002`` names.  Callers with session/bundle pass the derived list so
    the same static gate works for any project's SYS requirements.
    """
    req_ids: List[str] = []
    sys_reqs = getattr(bundle, "system_requirements", None) if bundle is not None else None
    deliverables = getattr(sys_reqs, "stage_deliverables", None) if sys_reqs is not None else None
    if deliverables:
        req_ids = [str(item.req_id) for item in deliverables if getattr(item, "req_id", None)]
    if not req_ids and session is not None:
        tasks = getattr(session, "tasks", {}) or {}
        req_ids = [
            str(getattr(task, "req_id"))
            for task in tasks.values()
            if getattr(task, "kind", None) == TaskKind.SYS and getattr(task, "req_id", None)
        ]
        if not req_ids:
            states = getattr(getattr(session, "state_events", None), "states", None) or []
            req_ids = [str(getattr(state, "owner_req")) for state in states if getattr(state, "owner_req", None)]
    return [
        f"game/src/systems/{rid.lower()}/{rid.lower()}_system.json"
        for rid in sorted(set(req_ids))
    ]


def static_violations(
    files: Iterable[Dict[str, Any]],
    *,
    system_declarations: Optional[Sequence[str]] = None,
) -> List[str]:
    """确定性静态门：必备文件（含两个集成测试）、骨架残留、入口引用、写域，
    以及集成测试假声明门（禁内嵌 transitions/on_input/on_event 定义、
    runtime_integration 必须加载真实 sys-001/sys-002 *_system.json）。

    files: [{path, text}]（text 可缺省，此时只查路径面）。生产侧
    （service INTEG.RUNTIME.STATIC.v1，审校前）与总合流侧（total_verify
    E8_INTEG_RUNTIME_STATIC，落盘后）共用：任一必备文件缺失即整包拒绝，
    改版漏交测试文件不再靠审校模型放行与否；内嵌假声明/未加载真实声明
    同样整包拒绝并点名文件，不靠审校模型自觉（假声明曾被反复复制）。
    """
    violations: List[str] = []
    declarations = (
        [str(path) for path in system_declarations]
        if system_declarations is not None
        else list(REAL_SYSTEM_DECLARATIONS)
    )
    file_list = list(files)
    paths = [str(f.get("path") or "") for f in file_list]
    for rel in REQUIRED_FILES:
        if rel not in paths:
            if rel in REQUIRED_TEST_FILES:
                violations.append(
                    f"联调包缺少必备集成测试文件 {rel}"
                    "（整包替换漏交即删除上一版测试，整包拒绝）")
            else:
                violations.append(f"联调包缺少必备文件 {rel}")
    for entry in file_list:
        path = str(entry.get("path") or "")
        if path and not is_path_allowed(path, WRITE_SCOPE):
            violations.append(f"联调产物超出写域: {path}")
        # 写域目录（gdd-m01/）内仍禁写受管文件：module_binding 由合流器
        # 确定性再生，系统声明/generated 只消费不改写。
        if path.endswith("/module_binding.json") or path.endswith("_system.json") \
                or "/generated/" in path:
            violations.append(f"联调产物禁写受管文件: {path}")
        text = entry.get("text")
        if not isinstance(text, str):
            continue
        lowered = text.lower()
        for marker in RESIDUE_MARKERS:
            if marker.lower() in lowered:
                violations.append(f"{path} 含骨架残留字样 {marker}")
        if path == "game/index.html" and "./src/main.js" not in text:
            violations.append("game/index.html 未引用 ./src/main.js")
        if path.startswith(INTEGRATION_TEST_DIR):
            embedded = sorted({label for pattern, label
                               in _EMBEDDED_DECLARATION_PATTERNS
                               if pattern.search(text)})
            if embedded:
                violations.append(
                    f"{path} 内嵌自造系统声明定义（{'、'.join(embedded)}）："
                    "集成测试禁止内嵌 transitions/on_input/on_event 声明，"
                    "必须加载真实 "
                    + " 与 ".join(declarations)
                    + " 原文件，整包拒绝")
    # 真实声明加载门：runtime_integration 在交付内且有全文时，两个真实
    # 声明都必须被加载（缺文件已由必备文件门点名，不重复报）。
    runtime_text = next(
        (str(f.get("text")) for f in file_list
         if str(f.get("path") or "") == RUNTIME_TEST_FILE
         and isinstance(f.get("text"), str)), None)
    if runtime_text is not None:
        for rel in declarations:
            if not _loads_real_declaration(runtime_text, rel):
                violations.append(
                    f"{RUNTIME_TEST_FILE} 未加载真实系统声明 {rel}"
                    "（须 fs read+JSON.parse 或 import 该原文件）："
                    "集成测试只能用真实声明，禁止内嵌自造 "
                    "transitions/on_input/on_event，整包拒绝")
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

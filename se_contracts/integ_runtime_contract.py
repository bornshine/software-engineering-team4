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

from typing import Iterable, List

from se_contracts.schemas import TaskKind, TaskRecord

GROUP_ID = "TG-INTEG-RUNTIME"
TASK_ID = "INTEG-RUNTIME"
CHECKPOINT = f"{GROUP_ID}-M1"
TITLE = "运行时联调：系统声明与生成索引接入入口"

#: 与 execution_plane.integ_runtime.WRITE_SCOPE 逐项一致（精确到文件/目录）。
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

GUIDANCE_NOTE = (
    "INTEG-RUNTIME 正式联调包：把全部已合入 SYS 系统声明与叙事/美术/音频 "
    "generated 索引真正接入运行时入口（main.js 不再是 TECH 骨架占位）。"
    "只消费 *_system.json / generated 索引 / module_binding，禁止改写它们；"
    "反馈选择按索引 binds/when 通用解析，禁止硬编码 line/asset id。"
)


def production_task_ids(task_ids: Iterable[str]) -> List[str]:
    """规范化 INTEG-RUNTIME 的生产任务依赖（与 L3 ``build_task`` 同序同集）。"""
    return sorted({str(tid) for tid in task_ids if str(tid).strip()})


def build_runtime_integration_task(production_ids: Iterable[str], engine=None) -> TaskRecord:
    """Construct the L2 INTEG-RUNTIME task record.

    Field-by-field parity with ``execution_plane.integ_runtime.build_task`` is
    asserted by tests; changing either side without the other fails CI.
    """
    from .release_plan import runtime_scope_for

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
        writable_paths=list(runtime_scope_for(engine)),
        guidance_notes=[GUIDANCE_NOTE],
    )

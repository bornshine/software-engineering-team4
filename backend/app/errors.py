from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ErrorEnvelope(BaseModel):
    code: str
    title: str
    meaning: str
    action: str
    layer: str = "system"
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


ERROR_CATALOG: dict[str, dict[str, Any]] = {
    "PROJECT_NOT_FOUND": {
        "title": "未找到目标项目",
        "meaning": "请求的项目编号不存在或已被移除。",
        "action": "请从项目列表重新选择或创建新项目。",
        "layer": "system",
        "retryable": False,
        "status_code": 404,
    },
    "INVALID_STATE": {
        "title": "当前阶段不允许此操作",
        "meaning": "该项目尚未到达执行本操作所需的前置阶段或已锁定。",
        "action": "请先完成前置步骤或检查当前门禁状态。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
    "JOB_CONFLICT": {
        "title": "项目已有进行中的后台任务",
        "meaning": "同一项目正在执行互斥作业，已返回当前活跃作业编号供接管。",
        "action": "请接管并继续观察当前实时进度，无需重复触发。",
        "layer": "system",
        "retryable": True,
        "status_code": 409,
    },
    "WORKSPACE_LOCKED": {
        "title": "工作区已被另一实例占用",
        "meaning": "同一项目同一时间只允许一个有效写入者；该工作区正被另一个运行中的服务实例写入或执行任务，本次操作已拒绝。",
        "action": "请等待占用实例完成或关闭后再重试；不要同时在两个实例里修改同一项目。",
        "layer": "system",
        "retryable": True,
        "status_code": 409,
    },
    "TASK_NOT_FOUND": {
        "title": "未找到目标任务",
        "meaning": "请求的任务编号不属于当前项目或已被移除。",
        "action": "请刷新项目任务列表后重新选择任务。",
        "layer": "l3",
        "retryable": False,
        "status_code": 404,
    },
    "MODEL_UNAVAILABLE": {
        "title": "模型槽位暂无可用模型",
        "meaning": "真实模式下未配置有效密钥或模型池内所有候选模型均未通过探活。",
        "action": "请在模型中心配置可用模型或环境变量密钥，或点击一键探活切模重试。",
        "layer": "llm",
        "retryable": True,
        "status_code": 503,
    },
    "MODEL_TRUNCATED": {
        "title": "模型输出被长度截断或思考超限",
        "meaning": "上游模型达到输出上限或思考字数超出护栏，且备用模型切模耗尽。",
        "action": "请一键探活切模重试，或前往模型中心切换更大上下文窗口的模型。",
        "layer": "llm",
        "retryable": True,
        "status_code": 502,
    },
    "MODEL_FORMAT_INVALID": {
        "title": "模型结构化输出多次校验未通过",
        "meaning": "模型返回内容在自动纠偏上限后仍不满足严格数据结构契约。",
        "action": "请点击一键探活切模重试，或更换结构化输出更稳定的模型。",
        "layer": "llm",
        "retryable": True,
        "status_code": 502,
    },
    "L1_AUDIT_BLOCKED": {
        "title": "策划案体检存在阻断问题",
        "meaning": "存在重复编号、引擎实现黑名单词、空验收条款或亮点锚点数量不合规。",
        "action": "请执行定向修补，或在达到修补上限后人工定向修订/显式豁免。",
        "layer": "l1",
        "retryable": True,
        "status_code": 422,
    },
    "L2_HANDSHAKE_FAILED": {
        "title": "冻结策划包交接安检未通过",
        "meaning": "策划包缺少导演签字、规范化哈希校验不匹配或亮点锚点不完整。",
        "action": "请返回 L1 完成签字冻结后再送入 L2。",
        "layer": "l2",
        "retryable": False,
        "status_code": 422,
    },
    "L2_DAG_INVALID": {
        "title": "垂直切片任务图校验失败",
        "meaning": "任务图存在重名节点、真实依赖环路或独占写域冲突。",
        "action": "请重新生成排期规划，或检查引擎写域插件规则。",
        "layer": "l2",
        "retryable": True,
        "status_code": 422,
    },
    "L2_ADJUDICATION_REQUIRED": {
        "title": "需要进入 L2 紧急裁决室拍板",
        "meaning": "触发了切片越界微调、时间预算超期、连续同错熔断或主动改案请求。",
        "action": "请在紧急裁决弹窗中查看当前可用方案及其影响，并选择处理方式。",
        "layer": "l2",
        "retryable": False,
        "status_code": 409,
    },
    "L2_REVISION_REJECTED": {
        "title": "受控改案未通过校验",
        "meaning": "本次修改没有形成可提交的新版策划包。",
        "action": "请根据拒绝原因检查裁决批注和受影响的需求，再提交裁决。",
        "layer": "l2",
        "retryable": False,
        "status_code": 422,
    },
    "L3_WRITE_SCOPE_VIOLATION": {
        "title": "检测到越界文件写入",
        "meaning": "沙箱内出现了超出独占写域与平台托管白名单的野生文件改动。",
        "action": "已拦截本次合流，请定向返工修复写域范围。",
        "layer": "l3",
        "retryable": True,
        "status_code": 422,
    },
    "L3_RELEASE_GATE_BLOCKED": {
        "title": "终验可玩硬门未通过",
        "meaning": "游戏尚未通过真实引擎构建、无头入口运行硬门或独立总终验，禁止封版。",
        "action": "请根据阻断项打回指定模块返工，通过后再封版。",
        "layer": "l3",
        "retryable": True,
        "status_code": 422,
    },
    "ENGINE_PLUGIN_ERROR": {
        "title": "引擎插件加载或执行异常",
        "meaning": "指定的游戏引擎插件未找到、本机环境未就绪或校验脚本异常。",
        "action": "请在引擎中心查看探测状态或刷新加载插件。",
        "layer": "engine",
        "retryable": True,
        "status_code": 400,
    },
    "VALIDATION_ERROR": {
        "title": "请求参数不符合接口契约",
        "meaning": "传入的字段名、类型或枚举值未通过严格契约校验。",
        "action": "请检查输入项后重试。",
        "layer": "system",
        "retryable": False,
        "status_code": 422,
    },
    "INTERNAL_ERROR": {
        "title": "系统内部处理异常",
        "meaning": "服务端发生未预期的运行错误，详情已记录到协作日志。",
        "action": "请查看错误详情后重试或反馈排查。",
        "layer": "system",
        "retryable": True,
        "status_code": 500,
    },
    "STATE_CONFLICT": {
        "title": "状态已被更新，请求基于旧版本",
        "meaning": "请求携带的期望版本号与当前持久化状态不一致，已拒绝覆盖。",
        "action": "请刷新项目状态后基于最新版本重试。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
    "APPROVAL_REQUIRED": {
        "title": "缺少有效的人工确认",
        "meaning": "该操作需要针对当前对象版本与指纹的人工确认记录，但现有确认缺失、被拒或已失效。",
        "action": "请先查看当前对象并重新确认后再执行。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
    "STALE_OBJECT": {
        "title": "目标对象已过期",
        "meaning": "目标候选、报告、确认或快照已被后续变更追溯失效，不能继续作为有效依据。",
        "action": "请重新检查最新产物并重新确认。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
    "TWEAK_SCOPE_INVALID": {
        "title": "微调范围无效",
        "meaning": "微调指令缺少可确定的目标对象，或目标不属于当前切片、范围存在歧义，已拒绝执行。",
        "action": "请明确选择目标工种、资产或文件范围后重试。",
        "layer": "system",
        "retryable": False,
        "status_code": 422,
    },
    "SNAPSHOT_INVALID": {
        "title": "切片快照不可用",
        "meaning": "当前切片没有可核对的独立候选快照，或请求中的快照版本/指纹与当前候选不一致。",
        "action": "请刷新候选快照并基于最新版本确认。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
    "BUDGET_AUTH_REQUIRED": {
        "title": "预算超支需人工授权",
        "meaning": "预计总耗时已超过人工授权的总预算，系统已停在超支前安全点等待授权，不会悄悄继续。",
        "action": "请到裁决室选择追加预算、缩减范围或暂停。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
    "RECOVERY_REQUIRED": {
        "title": "存在未完成的恢复事项",
        "meaning": "上一次任务被中断或恢复未完成，需要人工选择重新验证或重跑后才能继续。",
        "action": "请先处理恢复提示。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
    "IDEMPOTENCY_CONFLICT": {
        "title": "重复请求与已有决定不一致",
        "meaning": "相同的幂等请求编号已对应另一项人工决定，已拒绝混淆两者的结果。",
        "action": "请使用新的请求编号或确认已有决定结果。",
        "layer": "system",
        "retryable": False,
        "status_code": 409,
    },
}


class WorkbenchError(Exception):
    def __init__(
        self,
        code: str,
        *,
        meaning: str | None = None,
        action: str | None = None,
        layer: str | None = None,
        retryable: bool | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        meta = ERROR_CATALOG.get(code, ERROR_CATALOG["INTERNAL_ERROR"])
        self.status_code = status_code or int(meta["status_code"])
        self.envelope = ErrorEnvelope(
            code=code,
            title=str(meta["title"]),
            meaning=meaning or str(meta["meaning"]),
            action=action or str(meta["action"]),
            layer=layer or str(meta["layer"]),
            retryable=meta["retryable"] if retryable is None else retryable,
            details=details or {},
        )
        super().__init__(f"[{code}] {self.envelope.meaning}")


def list_error_catalog() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for code, meta in ERROR_CATALOG.items():
        items.append(
            {
                "code": code,
                "title": meta["title"],
                "meaning": meta["meaning"],
                "action": meta["action"],
                "layer": meta["layer"],
                "retryable": meta["retryable"],
                "status_code": meta["status_code"],
            }
        )
    return items

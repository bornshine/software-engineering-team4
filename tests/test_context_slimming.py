"""L3 上下文裁剪（context slimming）回归测试。

背景：未裁剪的 TECH-001 上下文约 29.7k 字符，便宜模型因此推理失控/超时
（real-e2e 证据见 .runtime_spool/monitor/real_e2e/context_minimal_plan.json）。

本测试锁定裁剪规则，并确保「裁剪不丢必要信息」：

- 去掉：反向索引 referenced_by、与工种无关的 SYS×SYS 仲裁对、脚手架/绑定工种
  无用的 meaning 与 inputs.source_text、requirement 内逐字重复的副本；
- 保留：required_files、writable_paths、guidance_notes、本任务 requirements、
  state/event 正向声明（id / value_type / owner_req / exposed_state_ids /
  emitted_event_ids）以及「必须含必需文件、可补辅助文件」的输出约束。

为复现真实体量，测试在 fixture 交接包之上注入与 handoff/proj-cc59fe 同规模的
状态/事件契约（14 states / 16 events / 28 inputs，每项约 20 条反向索引）与
28 对 SYS×SYS 仲裁矩阵。
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from se_contracts.context import (
    OUTPUT_FILE_POLICY,
    build_output_contract,
    pack_task_context,
)
from se_contracts.contracts_builder import build_asset_schemas_contract, build_state_events_contract
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import (
    EventContractItem,
    InputActionDef,
    SessionState,
    StateContractItem,
    StateEventsContract,
    SystemInteractionRule,
    TaskKind,
    TaskRecord,
    TechProfile,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJ_HANDOFF = ROOT / "handoff" / "proj-cc59fe" / "v1.0.0"

SYS_IDS = [f"SYS-{i:03d}" for i in range(1, 9)]
#: 每个状态/事件被多少下游任务反向引用（真实交接包里 13~27 条）。
REFERENCERS = [
    "SYS-001",
    "SYS-002",
    "SYS-003",
    "REQ-NAR-SCN001-001",
    "REQ-NARR-SCN002-01",
    "REQ-NARR-SCN005-01",
    "NRV-SCN006-01",
    "REQ-ART-COMMON-SYS001-01",
    "REQ-ART-SCN001",
    "REQ-ART-SCN002-001",
    "ART-SCN003-001",
    "ART-SCN-005-001",
    "REQ-AUD-COMMON-SYS001-01",
    "AUD-SCN-001-001",
    "REQ-AUDIO-SCN-002-001",
    "AUD-SCN-004-001",
    "REQ-AUD-SCN005-001",
    "REQ-AUDIO-SCN-007",
    "REQ-SCN-008-AUDIO-001",
    "REQ-AUD-SCN-009-CHAIN-CLOSE",
]

STATE_NAMES = [
    ("ST_CASE_OPEN", "bool", "案件是否已进入可调查的固定取证框架"),
    ("ST_FRAGMENTS_INSPECTED", "int[0..N]", "已观察证据碎片的只读计数，用于解锁后续证词"),
    ("ST_TESTIMONY_GAPS", "int[0..N]", "证词之间尚未闭合的矛盾缺口数"),
    ("ST_VERIFIED_ANCHORS", "int[0..N]", "已被双视角共同确认的锚点数量"),
    ("ST_NARRATOR_FOCUS", "enum", "当前旁白视角焦点所在的取证对象"),
    ("ST_SIDE_EVIDENCE_BOUND", "int[0..N]", "已绑定到旁白焦点的旁证数量"),
    ("ST_PROCESS_STAGE", "enum_int(0..3)", "官署流程推进到的阶段"),
    ("ST_EXPLOIT_TAGS", "int[0..N]", "已标记的权贵侵占线索数量"),
    ("ST_CAPABILITY_GAP", "int[0..N]", "已登记的才能缺口数量"),
    ("ST_WAGE_ARREARS", "int[0..N]", "累计欠薪额度"),
    ("ST_CHAIN_LOCKED", "bool", "证据链是否已锁定闭合"),
    ("ST_ENDING_READ", "enum", "结局复读分支"),
    ("ST_AUDIT_RECORD", "int[0..N]", "审计记录条目数"),
    ("ST_COURT_SUSPICION", "int(0..100)", "朝堂对取经人一行身份的实时疑心值"),
]

EVENT_NAMES = [
    ("EVT_CASE_OPENED", "案件进入可调查状态"),
    ("EVT_FRAGMENT_INSPECTED", "一条证据被观察并落入只读计数"),
    ("EVT_TESTIMONY_CONTRADICTED", "两份证词出现可举证矛盾"),
    ("EVT_SIDE_EVIDENCE_BOUND", "旁证被绑定到当前旁白焦点"),
    ("EVT_NARRATOR_FOCUS_CHANGED", "旁白焦点切换到新的取证对象"),
    ("EVT_PROCESS_STEP_ORDERED", "官署流程被推进一步"),
    ("EVT_EXPLOIT_TAGS_MARKED", "权贵侵占线索被标记"),
    ("EVT_CAPABILITY_MISMATCH_TAGGED", "才能缺口被登记"),
    ("EVT_WAGE_ARREARS_RECORDED", "欠薪额度被记录"),
    ("EVT_CHAIN_LOCKED", "证据链锁定闭合"),
    ("EVT_ENDING_REREAD", "结局复读被触发"),
    ("EVT_AUDIT_RECORDED", "审计记录落账"),
    ("EVT_DEBATE_EXPOSED", "身份暴露或疑心值满溢触发朝堂危机"),
    ("EVT_RELOCATION_BAIT_EXPOSED", "调任诱饵被识破"),
    ("EVT_UNPAID_TASK_EXPOSED", "无偿差事被公开举证"),
    ("EVT_DRINK_RIVER_WATER", "误饮子母河水并初染印记"),
]

MATRIX_RULE_TEMPLATE = (
    "同帧同时命中 {a} 的输入链与 {b} 的输入链时，两系统的状态写入必须串行化："
    "先结算属主系统的不可逆写入，再由对端系统基于最新状态重算，禁止各自读取旧快照；"
    "若两端在同一帧都声明了终局事件，则以先落账的一方为准，另一方降级为旁证记录，"
    "不得重复触发终局分支，也不得回滚已提交的不可逆状态。"
)


def _build_matrix() -> list[SystemInteractionRule]:
    """复刻真实交接包的 28 对 SYS×SYS 仲裁规则（C(8,2)）。"""
    rules: list[SystemInteractionRule] = []
    for i, first in enumerate(SYS_IDS):
        for second in SYS_IDS[i + 1 :]:
            rules.append(
                SystemInteractionRule(
                    pair=[first, second],
                    concurrent_trigger=MATRIX_RULE_TEMPLATE.format(
                        a=first, b=second
                    ),
                    resolution_rule=MATRIX_RULE_TEMPLATE.format(a=second, b=first),
                )
            )
    return rules


def _build_contract(source: StateEventsContract) -> StateEventsContract:
    """按真实体量扩写状态/事件契约（保留 fixture 原有条目，只补足规模）。"""
    states = list(source.states) + [
        StateContractItem(
            id=state_id,
            value_type=value_type,
            owner_req=SYS_IDS[idx % len(SYS_IDS)],
            referenced_by=list(REFERENCERS),
            meaning=meaning,
        )
        for idx, (state_id, value_type, meaning) in enumerate(STATE_NAMES)
        if state_id not in {s.id for s in source.states}
    ]
    events = list(source.events) + [
        EventContractItem(
            id=event_id,
            owner_req=SYS_IDS[idx % len(SYS_IDS)],
            referenced_by=list(REFERENCERS),
            meaning=meaning,
        )
        for idx, (event_id, meaning) in enumerate(EVENT_NAMES)
        if event_id not in {e.id for e in source.events}
    ]
    inputs = list(source.inputs) + [
        InputActionDef(
            id=f"IN_SYS_{idx:03d}_1_2A11C2",
            req_id=SYS_IDS[idx % len(SYS_IDS)],
            source_text=f"玩家在第 {idx} 条交互链上提交的原始动作描述（含隐藏与取证双路径）",
        )
        for idx in range(28)
    ]
    return source.model_copy(update={"states": states, "events": events, "inputs": inputs})


def _make_bundle():
    bundle = load_handoff_bundle(FIXTURE)
    return bundle.model_copy(
        update={
            "system_requirements": bundle.system_requirements.model_copy(
                update={"system_interaction_matrix": _build_matrix()}
            )
        }
    )


def _make_session(bundle, tasks) -> SessionState:
    source = StateEventsContract(
        source_sha256="0" * 64,
        states=[],
        events=[],
        inputs=[],
    )
    # 先用真实 fixture 生成含 fixture 自有 ID 的契约，再按真实体量扩写
    from se_contracts.contracts_builder import build_state_events_contract

    fixture_contract, _ = build_state_events_contract(bundle)
    return SessionState(
        project_id=bundle.manifest.project_id,
        spec_version=bundle.manifest.spec_version,
        canonical_sha256=bundle.manifest.canonical_sha256,
        scope_tier=bundle.manifest.scope_tier,
        handoff_dir=str(FIXTURE),
        tech_profile=TechProfile(engine_plugin_id="html5-web"),
        state_events=_build_contract(fixture_contract or source),
        asset_schemas=build_asset_schemas_contract(),
        tasks={task.task_id: task for task in tasks},
    )


def _tech_task() -> TaskRecord:
    return TaskRecord(
        task_id="TECH-001",
        title="技术定型与共享契约骨架",
        kind=TaskKind.TECH,
        dev_stage="DEV_STAGE_1",
        role="ROLE_TECH_LEAD",
        writable_paths=["game/"],
        guidance_notes=["先落 game/package.json 再落入口文件。"],
    )


def _kind_task(kind: TaskKind, req_id: str, *, gdd_ref: str | None = None, depends_on=None) -> TaskRecord:
    slug = req_id.lower()
    return TaskRecord(
        task_id=req_id,
        title=f"{kind.value} {req_id}",
        kind=kind,
        dev_stage="DEV_STAGE_2",
        role=f"ROLE_{kind.value}",
        req_id=req_id,
        gdd_ref=gdd_ref,
        depends_on=list(depends_on or []),
        writable_paths=[f"game/out/{slug}/"],
        guidance_notes=[f"{req_id} 的补充指导。"],
    )


def _size(payload) -> int:
    return len(json.dumps(payload, ensure_ascii=False))


def _legacy_context(session: SessionState, bundle, task: TaskRecord) -> dict:
    """重建裁剪前的等价 payload（用于测量真实裁剪比例）。

    裁剪只做了几件事：删 referenced_by / 删散文字段 / 删无关矩阵对 / 删 requirement
    内重复副本，因此把这几类字段按原样填回即可还原旧体积。
    """
    ctx = pack_task_context(session, bundle, task)
    legacy = copy.deepcopy(ctx)

    legacy["tech_profile_excerpt"] = session.tech_profile.model_dump(mode="json")

    rules = [r.model_dump(mode="json") for r in bundle.system_requirements.system_interaction_matrix]
    if task.kind == TaskKind.TECH:
        if rules:
            legacy["system_interaction_matrix"] = rules
    elif task.kind == TaskKind.SYS:
        scoped = [r for r in rules if not r["pair"] or task.req_id in r["pair"]]
        if scoped:
            legacy["system_interaction_matrix"] = scoped
    elif task.kind == TaskKind.INTEG:
        scoped = [
            r for r in rules if not r["pair"] or any(dep in r["pair"] for dep in task.depends_on)
        ]
        if scoped:
            legacy["system_interaction_matrix"] = scoped

    contract = session.state_events
    if contract:
        state_ids = {s["id"] for s in legacy["state_event_contract"]["states"]}
        event_ids = {e["id"] for e in legacy["state_event_contract"]["events"]}
        input_ids = {i["id"] for i in legacy["state_event_contract"]["inputs"]}
        legacy["state_event_contract"]["states"] = [
            s.model_dump(mode="json") for s in contract.states if s.id in state_ids
        ]
        legacy["state_event_contract"]["events"] = [
            e.model_dump(mode="json") for e in contract.events if e.id in event_ids
        ]
        legacy["state_event_contract"]["inputs"] = [
            i.model_dump(mode="json") for i in contract.inputs if i.id in input_ids
        ]

    if task.kind == TaskKind.SYS:
        item = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id)
        legacy["requirement"] = item.model_dump(mode="json")
    elif task.kind == TaskKind.NAR:
        item = next(d for d in bundle.narrative_requirements.stage_deliverables if d.req_id == task.req_id)
        legacy["requirement"] = item.model_dump(mode="json")
    elif task.kind == TaskKind.ART:
        item = next(d for d in bundle.art_requirements.stage_deliverables if d.req_id == task.req_id)
        legacy["requirement"] = item.model_dump(mode="json")
    elif task.kind == TaskKind.AUD:
        item = next(d for d in bundle.audio_requirements.stage_deliverables if d.req_id == task.req_id)
        legacy["requirement"] = item.model_dump(mode="json")
    elif task.kind == TaskKind.INTEG:
        gdd = next(m for m in bundle.gdd_index.modules if m.gdd_id == task.gdd_ref)
        legacy["requirement"] = {
            "gdd_module": gdd.model_dump(mode="json"),
            "child_deliverables": ctx["requirement"]["child_deliverables"],
        }
    return legacy


class ContextSlimmingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = _make_bundle()
        cls.tech = _tech_task()
        cls.sys = _kind_task(TaskKind.SYS, "SYS-001", gdd_ref="GDD-M01", depends_on=["TECH-001"])
        cls.nar = _kind_task(TaskKind.NAR, "NAR-001", gdd_ref="GDD-M01", depends_on=["TECH-001"])
        cls.art = _kind_task(TaskKind.ART, "ART-001", gdd_ref="GDD-M01", depends_on=["TECH-001"])
        cls.aud = _kind_task(TaskKind.AUD, "AUD-001", gdd_ref="GDD-M01", depends_on=["TECH-001"])
        cls.integ = _kind_task(
            TaskKind.INTEG,
            "INTEG-GDD-M01",
            gdd_ref="GDD-M01",
            depends_on=["SYS-001", "NAR-001", "ART-001", "AUD-001"],
        )
        cls.session = _make_session(
            cls.bundle,
            [cls.tech, cls.sys, cls.nar, cls.art, cls.aud, cls.integ],
        )

    # ------------------------------------------------------------------
    # 1. TECH：整段 system_interaction_matrix 与 referenced_by 消失，体积 < 原 40%
    # ------------------------------------------------------------------
    def test_01_tech_context_drops_matrix_and_reverse_index(self) -> None:
        ctx = pack_task_context(self.session, self.bundle, self.tech)
        serialized = json.dumps(ctx, ensure_ascii=False)
        self.assertNotIn("system_interaction_matrix", ctx)
        self.assertNotIn("referenced_by", serialized)
        for state in ctx["state_event_contract"]["states"]:
            self.assertEqual(set(state), {"id", "value_type", "owner_req"})
        for event in ctx["state_event_contract"]["events"]:
            self.assertEqual(set(event), {"id", "owner_req"})
        for action in ctx["state_event_contract"]["inputs"]:
            self.assertEqual(set(action), {"id", "req_id"})

        legacy = _legacy_context(self.session, self.bundle, self.tech)
        slim_size, legacy_size = _size(ctx), _size(legacy)
        # 真实 handoff：29,715 → 7,874（-73.5%）。这里要求至少砍掉 60%。
        self.assertGreater(legacy_size, 20_000, f"测试基线体量不足，无法验证真实裁剪: {legacy_size}")
        self.assertLess(
            slim_size,
            legacy_size * 0.4,
            f"TECH 上下文裁剪不足：{slim_size} vs legacy {legacy_size}",
        )

    # ------------------------------------------------------------------
    # 2. SYS：矩阵只保留含本 req_id 的对，正向声明与契约 ID 白名单完整
    # ------------------------------------------------------------------
    def test_02_sys_matrix_scoped_to_own_req_id(self) -> None:
        ctx = pack_task_context(self.session, self.bundle, self.sys)
        pairs = [tuple(rule["pair"]) for rule in ctx["system_interaction_matrix"]]
        # C(8,2)=28 对里只应留下含 SYS-001 的 7 对
        self.assertEqual(len(pairs), 7)
        for pair in pairs:
            self.assertIn("SYS-001", pair)
        serialized = json.dumps(ctx, ensure_ascii=False)
        self.assertNotIn("referenced_by", serialized)

        contract = ctx["state_event_contract"]
        self.assertTrue(contract["states"])
        self.assertTrue(contract["events"])
        for state in contract["states"]:
            self.assertEqual(set(state), {"id", "value_type", "owner_req", "meaning"})
        # 本任务的 requirement 条目（含正向 exposed/emitted 声明）必须保留
        requirement = ctx["requirement"]
        self.assertEqual(requirement["req_id"], "SYS-001")
        self.assertEqual([s["id"] for s in requirement["exposed_state_ids"]], ["ST_WATER_CURSE_STAGE"])
        self.assertEqual(
            sorted(e["id"] for e in requirement["emitted_event_ids"]),
            ["EVT_BREAK_CURSE", "EVT_DRINK_RIVER_WATER"],
        )
        # 契约 ID 白名单是 SYS 的硬约束，必须仍然存在且覆盖正向声明（按需求推导的权威契约）
        from se_contracts.context import sys_contract_for_checks
        expected_contract = sys_contract_for_checks(self.session, self.bundle)
        allowed = ctx["output_contract"]["allowed_contract_ids"]
        self.assertIn("ST_WATER_CURSE_STAGE", allowed["states"])
        self.assertIn("EVT_BREAK_CURSE", allowed["events"])
        self.assertEqual(len(allowed["states"]), len(expected_contract.states))

    # ------------------------------------------------------------------
    # 3. NAR / ART / AUD / INTEG 各自体积下降，且正向声明保留
    # ------------------------------------------------------------------
    def test_03_each_kind_shrinks_and_keeps_forward_declarations(self) -> None:
        for task in (self.nar, self.art, self.aud, self.integ):
            with self.subTest(kind=task.kind.value):
                ctx = pack_task_context(self.session, self.bundle, task)
                legacy = _legacy_context(self.session, self.bundle, task)
                slim_size, legacy_size = _size(ctx), _size(legacy)
                self.assertLess(slim_size, legacy_size, f"{task.kind.value} 未裁剪: {slim_size} vs {legacy_size}")
                self.assertNotIn("referenced_by", json.dumps(ctx, ensure_ascii=False))

                contract = ctx["state_event_contract"]
                self.assertTrue(contract["states"], f"{task.kind.value} 丢失状态正向声明")
                for state in contract["states"]:
                    self.assertIn("value_type", state)
                    self.assertIn("owner_req", state)
                for event in contract["events"]:
                    self.assertIn("owner_req", event)

                if task.kind == TaskKind.INTEG:
                    # 绑定工种不需要散文释义（只做 module_binding.json）
                    self.assertNotIn("meaning", contract["states"][0])
                else:
                    # NAR/ART/AUD 要写文案与美术/音频意图，散文释义必须保留
                    self.assertTrue(contract["states"][0].get("meaning"))

    def test_audio_binding_example_and_review_share_contract(self) -> None:
        from execution_plane.service import _audio_prompt

        original = copy.deepcopy(self.session.asset_schemas.schemas)
        ctx = pack_task_context(self.session, self.bundle, self.aud)
        self.assertEqual(self.session.asset_schemas.schemas, original)
        schema = ctx["asset_schema"]
        self.assertIn("intent", schema["optional"])
        rule = ctx["output_contract"]["audio_binding_rule"]
        example = json.loads(rule[rule.index("{"):])
        interval = example["binds"]["state_range"]
        self.assertEqual(set(interval), set(schema["binds_one_of"]["state_range"]))
        self.assertIs(type(interval["min"]), int)
        self.assertIs(type(interval["max"]), int)
        self.assertLess(interval["min"], interval["max"])
        self.assertIn("频率", example["intent"])
        self.assertIn("线性降至", example["intent"])
        self.assertIn("binds.event_trigger.event_id", rule)
        self.assertIn(rule, _audio_prompt(ctx))
        review = _audio_prompt(ctx, review=True)
        self.assertIn(rule, review)
        self.assertIn("不得要求规格外字段", review)

    def test_audio_prompt_is_scoped_to_audio(self) -> None:
        from execution_plane.service import _audio_prompt

        for ctx in ({}, pack_task_context(self.session, self.bundle, self.art)):
            self.assertEqual(_audio_prompt(ctx), "")
            self.assertEqual(_audio_prompt(ctx, review=True), "")

    def test_04_nar_art_aud_keep_their_requirement_entries(self) -> None:
        for task, expected_req in ((self.nar, "NAR-001"), (self.art, "ART-001"), (self.aud, "AUD-001")):
            with self.subTest(kind=task.kind.value):
                ctx = pack_task_context(self.session, self.bundle, task)
                requirement = ctx["requirement"]
                self.assertEqual(requirement["req_id"], expected_req)
                self.assertTrue(requirement["deliverable_spec"])
                self.assertTrue(requirement["linked_state_ids"])
                # 本任务的 trigger_event_ids 原样保留（ART 在 fixture 里本就没有绑定事件）
                expected_events = {
                    TaskKind.NAR: ["EVT_DRINK_RIVER_WATER", "EVT_BREAK_CURSE"],
                    TaskKind.ART: [],
                    TaskKind.AUD: ["EVT_DRINK_RIVER_WATER", "EVT_BREAK_CURSE"],
                }[task.kind]
                self.assertEqual(list(requirement["trigger_event_ids"]), expected_events)

    def test_05_integ_keeps_dependencies_and_binding_contract(self) -> None:
        ctx = pack_task_context(self.session, self.bundle, self.integ)
        requirement = ctx["requirement"]
        self.assertEqual(
            sorted(c["task_id"] for c in requirement["child_deliverables"]),
            ["ART-001", "AUD-001", "NAR-001", "SYS-001"],
        )
        # gdd_module 只保留顶层一份（去重），信息不丢
        self.assertEqual(ctx["gdd_module"]["gdd_id"], "GDD-M01")
        self.assertNotIn("gdd_module", requirement)
        self.assertEqual(
            ctx["output_contract"]["required_files"],
            ["game/src/modules/gdd-m01/module_binding.json"],
        )
        # 只保留「两端都在本模块依赖内」的仲裁对：28 对里本模块只有一个 SYS，全部剔除
        self.assertNotIn("system_interaction_matrix", ctx)

    # ------------------------------------------------------------------
    # 4. 不可裁剪项：required_files / writable_paths / guidance_notes / 输出约束
    # ------------------------------------------------------------------
    def test_06_mandatory_fields_survive(self) -> None:
        for task in (self.tech, self.sys, self.nar, self.art, self.aud, self.integ):
            with self.subTest(kind=task.kind.value):
                ctx = pack_task_context(self.session, self.bundle, task)
                self.assertTrue(ctx["output_contract"]["required_files"])
                self.assertEqual(ctx["writable_paths"], list(task.writable_paths))
                self.assertEqual(ctx["guidance_notes"], list(task.guidance_notes))
                # 防超产但不锁死多文件架构：上限必须覆盖必需文件且留足辅助文件余量
                required = ctx["output_contract"]["required_files"]
                max_files = ctx["output_contract"]["max_files"]
                self.assertGreaterEqual(max_files, len(required) + 8)
                if task.kind in (TaskKind.TECH, TaskKind.INTEG):
                    self.assertGreaterEqual(max_files, 32)
                self.assertEqual(ctx["output_contract"]["output_policy"], OUTPUT_FILE_POLICY)

    def test_07_output_contract_keeps_required_files_and_engine(self) -> None:
        contract = build_output_contract(self.tech, "html5-web")
        self.assertIn("game/index.html", contract["required_files"])
        self.assertEqual(contract["engine_plugin_id"], "html5-web")
        # 7 个必需文件 + 辅助文件（tools/、src/generated/ 等）余量：至少 32
        self.assertGreaterEqual(contract["max_files"], len(contract["required_files"]) + 8)
        self.assertGreaterEqual(contract["max_files"], 32)
        self.assertEqual(contract["output_policy"], OUTPUT_FILE_POLICY)

    def test_07b_output_policy_allows_auxiliary_files_and_forbids_dangling_refs(self) -> None:
        """policy 必须允许辅助文件（不再锁死为 only required_files），同时禁止悬空引用。"""
        self.assertIn("required_files", OUTPUT_FILE_POLICY)
        self.assertIn("辅助文件", OUTPUT_FILE_POLICY)
        self.assertIn("writable_paths", OUTPUT_FILE_POLICY)
        self.assertIn("不要引用不存在的文件", OUTPUT_FILE_POLICY)
        self.assertNotIn("不得输出额外文件", OUTPUT_FILE_POLICY)
        self.assertNotIn("不要输出额外文件", OUTPUT_FILE_POLICY)
        self.assertNotIn("不得超过 max_files", OUTPUT_FILE_POLICY)

    def test_08_context_keys_are_backward_compatible(self) -> None:
        """键名不得变化：下游 execution_plane / revision 指纹依赖固定键集合。"""
        expected_keys = {
            "task_id",
            "kind",
            "spec_version",
            "attempt",
            "attempt_epoch",
            "role",
            "requirement",
            "discipline_global_constraints",
            "gdd_module",
            "state_event_contract",
            "asset_schema",
            "canon_entries",
            "adr_entries",
            "reference_images",
            "reuse_references",
            "upstream_artifacts",
            "scenarios_readonly",
            "tech_profile_excerpt",
            "writable_paths",
            "output_contract",
            "acceptance_criteria",
            "previous_failures",
            "guidance_notes",
            "runtime_limits",
            "injected_faults",
        }
        ctx = pack_task_context(self.session, self.bundle, self.tech)
        allowed_optional = {
            "understanding_echo",
            "system_interaction_matrix",
            "visual_style_contract",
            "art_global_constraints_summary",
        }
        self.assertEqual(set(ctx) - expected_keys - allowed_optional, set())
        # 可选键按内容出现，不得新增未知键
        self.assertLessEqual(set(ctx), expected_keys | allowed_optional)
        self.assertEqual(set(ctx["state_event_contract"]), {"states", "events", "inputs"})

    def test_09_tech_profile_excerpt_keeps_runtime_fields(self) -> None:
        ctx = pack_task_context(self.session, self.bundle, self.tech)
        profile = ctx["tech_profile_excerpt"]
        for key in ("engine_plugin_id", "directories", "runtime_harness", "platform", "language"):
            self.assertIn(key, profile)
        self.assertNotIn("confirmed_by", profile)
        self.assertNotIn("confirmed_at", profile)

    def test_10_requirement_keeps_acceptance_text_when_not_duplicated(self) -> None:
        """只有逐字重复时才去重：内容不同则 requirement 内原文必须保留。"""
        ctx = pack_task_context(self.session, self.bundle, self.sys)
        requirement_acs = ctx["requirement"].get("acceptance_criteria")
        top_acs = [entry["text"] for entry in ctx["acceptance_criteria"]]
        if requirement_acs is None:
            # 允许去重，但顶层的 AC 文本必须覆盖同一批验收要求
            self.assertTrue(top_acs)
        else:
            self.assertEqual([str(x) for x in requirement_acs], top_acs)

    # ------------------------------------------------------------------
    # 5. ART/NAR 契约规则必须把 L1 确定性检查的硬约束告知模型
    # ------------------------------------------------------------------
    def test_11_art_context_declares_shared_base_frame_id_rule(self) -> None:
        """同 reuse_group 资产必须共用同一个 base_frame_id（ART.REUSE.DECLARED）。"""
        ctx = pack_task_context(self.session, self.bundle, self.art)
        rule = ctx["output_contract"]["binary_rule"]
        self.assertIn("同 reuse_group 内所有资产必须使用完全相同的 base_frame_id", rule)
        self.assertIn("ART.REUSE.DECLARED", rule)
        self.assertIn("base_frame_id", rule)
        self.assertIn("reuse_group 非空时必填", rule)
        # 直接调用 build_output_contract 同样生效（不依赖 pack 路径）
        direct = build_output_contract(self.art)
        self.assertIn("同 reuse_group 内所有资产必须使用完全相同的 base_frame_id", direct["binary_rule"])

    def test_12_nar_context_requires_per_item_event_and_state_coverage(self) -> None:
        """index.yaml 必须逐条覆盖 trigger_event_ids 与 linked_state_ids。"""
        ctx = pack_task_context(self.session, self.bundle, self.nar)
        rule = ctx["output_contract"]["index_rule"]
        self.assertIn("逐条覆盖", rule)
        self.assertIn("requirement.trigger_event_ids", rule)
        self.assertIn("requirement.linked_state_ids", rule)
        self.assertIn("when.event_trigger.event_id", rule)
        self.assertIn("when.state_condition.state_id", rule)
        self.assertIn("NAR.INDEX.COVERAGE", rule)
        # 规则引用的字段必须真实存在于本任务 requirement 中
        requirement = ctx["requirement"]
        self.assertTrue(requirement["trigger_event_ids"])
        self.assertTrue(requirement["linked_state_ids"])


@unittest.skipUnless(PROJ_HANDOFF.is_dir(), "proj-cc59fe handoff not present")
class RealHandoffContextRulesTest(unittest.TestCase):
    """用真实 handoff/proj-cc59fe 验证 ART/NAR 规则文案与字段可见性。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_handoff_bundle(PROJ_HANDOFF)
        contract, _ = build_state_events_contract(cls.bundle)
        nar_task = TaskRecord(
            task_id="REQ-NAR-SCN001-001",
            title="NAR SCN001",
            kind=TaskKind.NAR,
            dev_stage="DEV_STAGE_2",
            role="ROLE_NARRATIVE",
            req_id="REQ-NAR-SCN001-001",
            gdd_ref="GDD-M01",
            writable_paths=["game/data/narrative/req-nar-scn001-001/"],
        )
        cls.nar_task = nar_task
        cls.session = SessionState(
            project_id=cls.bundle.manifest.project_id,
            spec_version=cls.bundle.manifest.spec_version,
            canonical_sha256=cls.bundle.manifest.canonical_sha256,
            scope_tier=cls.bundle.manifest.scope_tier,
            handoff_dir=str(PROJ_HANDOFF),
            state_events=contract,
            asset_schemas=build_asset_schemas_contract(),
            tasks={nar_task.task_id: nar_task},
        )

    def test_real_nar_context_exposes_trigger_events_and_coverage_rule(self) -> None:
        ctx = pack_task_context(self.session, self.bundle, self.nar_task)
        requirement = ctx["requirement"]
        events = requirement["trigger_event_ids"]
        states = requirement["linked_state_ids"]
        self.assertTrue(events, "NAR requirement.trigger_event_ids 不应为空")
        for ev in (
            "EVT_CASE_OPENED",
            "EVT_FRAGMENT_INSPECTED",
            "EVT_NARRATOR_FOCUS_CHANGED",
            "EVT_SIDE_EVIDENCE_BOUND",
        ):
            self.assertIn(ev, events)
        self.assertTrue(states, "NAR requirement.linked_state_ids 不应为空")
        self.assertIn("ST_CASE_OPEN", states)
        # 正向契约声明里也带齐本任务需要覆盖的事件与状态
        contract_events = {e["id"] for e in ctx["state_event_contract"]["events"]}
        contract_states = {s["id"] for s in ctx["state_event_contract"]["states"]}
        self.assertTrue(set(events) <= contract_events)
        self.assertTrue(set(states) <= contract_states)

        rule = ctx["output_contract"]["index_rule"]
        self.assertIn("逐条覆盖", rule)
        self.assertIn("requirement.trigger_event_ids", rule)
        self.assertIn("when.event_trigger.event_id", rule)
        self.assertIn("NAR.INDEX.COVERAGE", rule)

    def test_real_art_context_declares_shared_base_frame_id_rule(self) -> None:
        art_req_ids = [
            "REQ-ART-COMMON-SYS001-01",
            "REQ-ART-COMMON-SYS001-02",
            "REQ-ART-SCN001",
            "REQ-ART-SCN002-001",
        ]
        deliverables = {d.req_id: d for d in self.bundle.art_requirements.stage_deliverables}
        for req_id in art_req_ids:
            with self.subTest(req_id=req_id):
                item = deliverables[req_id]
                self.assertTrue(item.reuse_group, f"{req_id} 应有 reuse_group")
                task = TaskRecord(
                    task_id=req_id,
                    title=req_id,
                    kind=TaskKind.ART,
                    dev_stage="DEV_STAGE_2",
                    role="ROLE_ART",
                    req_id=req_id,
                    gdd_ref="GDD-M01",
                    reuse_group=item.reuse_group,
                    writable_paths=[f"game/assets/art/{req_id.lower()}/"],
                )
                session = self.session.model_copy(
                    update={"tasks": {**self.session.tasks, task.task_id: task}}
                )
                ctx = pack_task_context(session, self.bundle, task)
                rule = ctx["output_contract"]["binary_rule"]
                self.assertIn("同 reuse_group 内所有资产必须使用完全相同的 base_frame_id", rule)
                self.assertIn("ART.REUSE.DECLARED", rule)
                self.assertIn("reuse_group 非空时必填", rule)
                self.assertEqual(ctx["requirement"].get("reuse_group"), item.reuse_group)


if __name__ == "__main__":
    unittest.main()

"""Single-system contract symbol ownership tests (Phase 2A/2B A2)."""

from __future__ import annotations

import unittest

from se_contracts import task_owned_contract_symbols
from se_contracts.context import pack_task_context
from se_contracts.scenario_runner import validate_scenarios
from se_contracts.schemas import (
    ApprovalSignature,
    ArtRequirements,
    AudioRequirements,
    CanonRegistry,
    EventContractItem,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InputActionDef,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
    OrchestratorError,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    SessionState,
    StateContractItem,
    StateDef,
    StateEventsContract,
    SystemDeliverable,
    SystemRequirements,
    TaskKind,
    TaskRecord,
    TechProfile,
)


def _build_fixture():
    sys1 = SystemDeliverable(
        req_id="SYS-001",
        tree_path="SYSTEMS/SYS-001",
        title="一键开门与胜负状态机",
        linked_gdd_ref="GDD-M01",
        priority="P0",
        size_hint="M",
        inputs=["IN_PRESS_BUTTON", "IN_CONFIRM_RESTART", "对外验收开门调用 se_drive(action)"],
        business_rules=["按下按钮或 finish 推进开门并置 won"],
        exposed_state_ids=[
            StateDef(id="ST_SE_STATE", value_type="enum<string>{playing,won}", meaning="胜负状态"),
            StateDef(id="ST_INPUT_LOCKED", value_type="bool", meaning="输入锁"),
            StateDef(id="ST_DOOR_OPEN_RATIO", value_type="float[0,1]", meaning="开门进度"),
        ],
        emitted_event_ids=[
            EventDef(id="EVT_FINISH_REQUESTED", meaning="唯一开门请求"),
            EventDef(id="EVT_DOOR_WON", meaning="开门通关"),
        ],
        acceptance_criteria=[
            "[SYS-001-AC1][HARD] 单击按钮开门进入 won。",
        ],
    )
    sys2 = SystemDeliverable(
        req_id="SYS-002",
        tree_path="SYSTEMS/SYS-002",
        title="门禁句一次换词",
        linked_gdd_ref="GDD-M02",
        priority="P0",
        size_hint="M",
        inputs=["IN_PICK_GATE_WORD", "IN_PICK_CANDIDATE", "IN_PRESS_BUTTON"],
        business_rules=["点词展开窄条，选词替换"],
        exposed_state_ids=[
            StateDef(id="ST_REWRITE_WINDOW_OPEN", value_type="bool", meaning="窄条展开"),
            StateDef(id="ST_RULE_WORD_ID", value_type="string", meaning="当前用词"),
        ],
        emitted_event_ids=[
            EventDef(id="EVT_REWRITE_WINDOW_OPENED", meaning="展开窄条"),
            EventDef(id="EVT_REWRITE_WINDOW_CLOSED", meaning="关闭窄条"),
        ],
        acceptance_criteria=[
            "[SYS-002-AC1][HARD] 点关键词展开窄条。",
        ],
    )
    sys3 = SystemDeliverable(
        req_id="SYS-003",
        tree_path="SYSTEMS/SYS-003",
        title="门后评语三档",
        linked_gdd_ref="GDD-M03",
        priority="P1",
        size_hint="S",
        inputs=["IN_EVT_DOOR_WON"],
        business_rules=["开门后按用词定档"],
        exposed_state_ids=[
            StateDef(id="ST_VERDICT_TIER", value_type="enum<string>{plain,noted,secret}", meaning="评语档位"),
        ],
        emitted_event_ids=[
            EventDef(id="EVT_VERDICT_RESOLVED", meaning="评语淡入"),
        ],
        acceptance_criteria=[
            "[SYS-003-AC1][HARD] 输出对应档位评语。",
        ],
    )
    # 纯消费/编排型系统：无自有状态、无自有发射事件，共享 SYS-001 / SYS-002 的输入
    sys4 = SystemDeliverable(
        req_id="SYS-004",
        tree_path="SYSTEMS/SYS-004",
        title="单屏构图与开门演出",
        linked_gdd_ref="GDD-M04",
        priority="P1",
        size_hint="M",
        inputs=["IN_PRESS_BUTTON", "IN_PICK_GATE_WORD", "IN_PICK_CANDIDATE", "IN_CONFIRM_RESTART"],
        business_rules=["根据共享状态排布单屏构图与焦点高亮"],
        exposed_state_ids=[],
        emitted_event_ids=[],
        acceptance_criteria=[
            "[SYS-004-AC1][HARD] 按共享状态切换构图与焦点。",
        ],
    )

    contract = StateEventsContract(
        source_sha256="fixture-sha",
        states=[
            StateContractItem(id="ST_SE_STATE", value_type="enum<string>{playing,won}", owner_req="SYS-001", referenced_by=["SYS-001"], meaning="胜负状态"),
            StateContractItem(id="ST_INPUT_LOCKED", value_type="bool", owner_req="SYS-001", referenced_by=["SYS-001"], meaning="输入锁"),
            StateContractItem(id="ST_DOOR_OPEN_RATIO", value_type="float[0,1]", owner_req="SYS-001", referenced_by=["SYS-001"], meaning="开门进度"),
            StateContractItem(id="ST_REWRITE_WINDOW_OPEN", value_type="bool", owner_req="SYS-002", referenced_by=["SYS-002"], meaning="窄条展开"),
            StateContractItem(id="ST_RULE_WORD_ID", value_type="string", owner_req="SYS-002", referenced_by=["SYS-002"], meaning="当前用词"),
            StateContractItem(id="ST_VERDICT_TIER", value_type="enum<string>{plain,noted,secret}", owner_req="SYS-003", referenced_by=["SYS-003"], meaning="评语档位"),
        ],
        events=[
            EventContractItem(id="EVT_FINISH_REQUESTED", owner_req="SYS-001", referenced_by=["SYS-001"], meaning="唯一开门请求"),
            EventContractItem(id="EVT_DOOR_WON", owner_req="SYS-001", referenced_by=["SYS-001"], meaning="开门通关"),
            EventContractItem(id="EVT_REWRITE_WINDOW_OPENED", owner_req="SYS-002", referenced_by=["SYS-002"], meaning="展开窄条"),
            EventContractItem(id="EVT_REWRITE_WINDOW_CLOSED", owner_req="SYS-002", referenced_by=["SYS-002"], meaning="关闭窄条"),
            EventContractItem(id="EVT_VERDICT_RESOLVED", owner_req="SYS-003", referenced_by=["SYS-003"], meaning="评语淡入"),
        ],
        inputs=[
            InputActionDef(id="IN_PRESS_BUTTON", req_id="SYS-001", source_text="IN_PRESS_BUTTON"),
            InputActionDef(id="IN_CONFIRM_RESTART", req_id="SYS-001", source_text="IN_CONFIRM_RESTART"),
            InputActionDef(id="IN_SE_DRIVE_ACTION", req_id="SYS-001", source_text="对外验收开门调用 se_drive(action)"),
            InputActionDef(id="IN_PICK_GATE_WORD", req_id="SYS-002", source_text="IN_PICK_GATE_WORD"),
            InputActionDef(id="IN_PICK_CANDIDATE", req_id="SYS-002", source_text="IN_PICK_CANDIDATE"),
            InputActionDef(id="IN_PRESS_BUTTON", req_id="SYS-002", source_text="IN_PRESS_BUTTON"),
            InputActionDef(id="IN_EVT_DOOR_WON", req_id="SYS-003", source_text="IN_EVT_DOOR_WON"),
            InputActionDef(id="IN_PRESS_BUTTON", req_id="SYS-004", source_text="IN_PRESS_BUTTON"),
            InputActionDef(id="IN_PICK_GATE_WORD", req_id="SYS-004", source_text="IN_PICK_GATE_WORD"),
            InputActionDef(id="IN_PICK_CANDIDATE", req_id="SYS-004", source_text="IN_PICK_CANDIDATE"),
            InputActionDef(id="IN_CONFIRM_RESTART", req_id="SYS-004", source_text="IN_CONFIRM_RESTART"),
        ],
    )

    bundle = HandoffBundle(
        source_dir="fixtures/inline",
        master_gdd_markdown="# Fixture GDD\n",
        manifest=Manifest(
            contract_version="1.2",
            project_id="one-click-door-fixture",
            spec_version="v1.0.0",
            canonical_sha256="a" * 64,
            scope_tier="S",
            lead_pillars=["gameplay"],
            derived_pillars=[],
            approval_signature=ApprovalSignature(status="APPROVED", approved_by="test"),
            interceptors_passed=InterceptorsPassed(
                linked_gdd_ref_integrity=True,
                system_no_how_blacklist_clean=True,
                cross_table_state_event_closed=True,
                feasibility_cold_reader_audit=True,
            ),
            files=[],
        ),
        gdd_index=GddIndex(
            schema_version="gdd_index/v1",
            source_document="gdd.md",
            modules=[
                GddModule(gdd_id="GDD-M01", title="开门", pillar_origin="gameplay", anchor_heading="# M01", summary="主状态机"),
                GddModule(gdd_id="GDD-M02", title="换词", pillar_origin="gameplay", anchor_heading="# M02", summary="门禁句换词"),
                GddModule(gdd_id="GDD-M03", title="评语", pillar_origin="gameplay", anchor_heading="# M03", summary="三档评语"),
                GddModule(gdd_id="GDD-M04", title="构图", pillar_origin="gameplay", anchor_heading="# M04", summary="单屏构图"),
            ],
        ),
        system_requirements=SystemRequirements(
            schema_version="system_requirements/v1.1",
            discipline="system",
            milestone_scope="fixture",
            global_constraints={},
            stage_deliverables=[sys1, sys2, sys3, sys4],
        ),
        narrative_requirements=NarrativeRequirements(
            schema_version="narrative_requirements/v1.1",
            discipline="narrative",
            milestone_scope="fixture",
            global_constraints={},
            stage_deliverables=[],
        ),
        art_requirements=ArtRequirements(
            schema_version="art_requirements/v1.1",
            discipline="art",
            milestone_scope="fixture",
            global_constraints={},
            stage_deliverables=[],
        ),
        audio_requirements=AudioRequirements(
            schema_version="audio_requirements/v1.1",
            discipline="audio",
            milestone_scope="fixture",
            global_constraints={},
            stage_deliverables=[],
        ),
        canon_registry=CanonRegistry(
            schema_version="canon_registry/v1",
            project_id="one-click-door-fixture",
            entries=[],
        ),
        adr_records=[],
    )
    session = SessionState(
        project_id="one-click-door-fixture",
        spec_version="v1.0.0",
        canonical_sha256="a" * 64,
        scope_tier="S",
        handoff_dir="fixtures/inline",
        state_events=contract,
        tech_profile=TechProfile(
            engine_plugin_id="godot4-2d",
            platform="desktop",
            language="GDScript",
            render="2d",
            data_format="json",
        ),
    )
    return bundle, session, contract, {"SYS-001": sys1, "SYS-002": sys2, "SYS-003": sys3, "SYS-004": sys4}


class TestSysScenarioOwnership(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle, self.session, self.contract, self.systems = _build_fixture()

    def test_validate_scenarios_rejects_foreign_input_event_and_final_state(self) -> None:
        sys1 = self.systems["SYS-001"]

        # 1. 外系统 input（IN_PICK_GATE_WORD 属 SYS-002）必须被拦
        bad_input = ScenarioSpec(
            scenario_id="SYS001-BAD-INPUT",
            req_id="SYS-001",
            covers=["SYS-001-AC1"],
            initial_state={"ST_SE_STATE": "playing", "ST_INPUT_LOCKED": False},
            steps=[
                ScenarioStep(frame=1, actions=[{"input": "IN_PRESS_BUTTON"}]),
                ScenarioStep(frame=2, actions=[{"input": "IN_PICK_GATE_WORD"}]),
            ],
            expect=ScenarioExpect(final_state={"ST_SE_STATE": "won"}, events_include=["EVT_DOOR_WON"]),
        )
        with self.assertRaises(OrchestratorError) as ctx_in:
            validate_scenarios([bad_input], sys1, self.contract)
        self.assertEqual(ctx_in.exception.code, "ERR_SCENARIO_INVALID")
        self.assertIn("IN_PICK_GATE_WORD", ctx_in.exception.details.get("foreign_inputs", []))

        # 2. 外系统 events_include（EVT_VERDICT_RESOLVED 属 SYS-003）必须被拦
        bad_event = ScenarioSpec(
            scenario_id="SYS001-BAD-EVENT",
            req_id="SYS-001",
            covers=["SYS-001-AC1"],
            initial_state={"ST_SE_STATE": "playing"},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_PRESS_BUTTON"}])],
            expect=ScenarioExpect(
                final_state={"ST_SE_STATE": "won"},
                events_include=["EVT_DOOR_WON", "EVT_VERDICT_RESOLVED"],
            ),
        )
        with self.assertRaises(OrchestratorError) as ctx_ev:
            validate_scenarios([bad_event], sys1, self.contract)
        self.assertEqual(ctx_ev.exception.code, "ERR_SCENARIO_INVALID")
        self.assertIn("EVT_VERDICT_RESOLVED", ctx_ev.exception.details.get("foreign_events", []))

        # 3. 外系统 final_state（ST_REWRITE_WINDOW_OPEN 属 SYS-002）必须被拦
        bad_state = ScenarioSpec(
            scenario_id="SYS001-BAD-STATE",
            req_id="SYS-001",
            covers=["SYS-001-AC1"],
            initial_state={"ST_SE_STATE": "playing", "ST_REWRITE_WINDOW_OPEN": True},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_PRESS_BUTTON"}])],
            expect=ScenarioExpect(
                final_state={"ST_SE_STATE": "won", "ST_REWRITE_WINDOW_OPEN": False},
                events_include=["EVT_DOOR_WON"],
            ),
        )
        with self.assertRaises(OrchestratorError) as ctx_st:
            validate_scenarios([bad_state], sys1, self.contract)
        self.assertEqual(ctx_st.exception.code, "ERR_SCENARIO_INVALID")
        self.assertIn("ST_REWRITE_WINDOW_OPEN", ctx_st.exception.details.get("foreign_states", []))

    def test_validate_scenarios_allows_foreign_events_in_events_exclude(self) -> None:
        sys1 = self.systems["SYS-001"]
        valid_with_exclude = ScenarioSpec(
            scenario_id="SYS001-VALID-EXCLUDE",
            req_id="SYS-001",
            covers=["SYS-001-AC1"],
            initial_state={"ST_SE_STATE": "playing", "ST_INPUT_LOCKED": False, "ST_DOOR_OPEN_RATIO": 0.0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_PRESS_BUTTON"}])],
            expect=ScenarioExpect(
                final_state={"ST_SE_STATE": "won", "ST_INPUT_LOCKED": True, "ST_DOOR_OPEN_RATIO": 1.0},
                events_include=["EVT_FINISH_REQUESTED", "EVT_DOOR_WON"],
                events_exclude=["EVT_REWRITE_WINDOW_OPENED", "EVT_VERDICT_RESOLVED"],
            ),
        )
        validate_scenarios([valid_with_exclude], sys1, self.contract)

    def test_consumer_only_system_sys004_rules(self) -> None:
        sys4 = self.systems["SYS-004"]
        syms = task_owned_contract_symbols(sys4, self.contract)
        self.assertTrue(syms["consumer_only"])
        self.assertEqual(syms["events"], [])
        self.assertEqual(syms["context_events"], [])
        self.assertEqual(
            syms["inputs"],
            ["IN_PRESS_BUTTON", "IN_PICK_GATE_WORD", "IN_PICK_CANDIDATE", "IN_CONFIRM_RESTART"],
        )
        # 推导自共享输入的同辈系统 SYS-001 / SYS-002，不包含无输入交集的 SYS-003 (ST_VERDICT_TIER)
        self.assertEqual(
            syms["states"],
            ["ST_SE_STATE", "ST_INPUT_LOCKED", "ST_DOOR_OPEN_RATIO", "ST_REWRITE_WINDOW_OPEN", "ST_RULE_WORD_ID"],
        )

        # 非空 events_include 必须被拦截
        bad_ev = ScenarioSpec(
            scenario_id="SYS004-BAD-EV",
            req_id="SYS-004",
            covers=["SYS-004-AC1"],
            initial_state={"ST_SE_STATE": "playing"},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_PRESS_BUTTON"}])],
            expect=ScenarioExpect(final_state={"ST_SE_STATE": "won"}, events_include=["EVT_DOOR_WON"]),
        )
        with self.assertRaises(OrchestratorError) as ctx_ev:
            validate_scenarios([bad_ev], sys4, self.contract)
        self.assertEqual(ctx_ev.exception.code, "ERR_SCENARIO_INVALID")
        self.assertEqual(ctx_ev.exception.details.get("allowed_events"), [])

        # 未共享输入的 SYS-003 状态 ST_VERDICT_TIER 必须被拦截
        bad_st = ScenarioSpec(
            scenario_id="SYS004-BAD-ST",
            req_id="SYS-004",
            covers=["SYS-004-AC1"],
            initial_state={"ST_VERDICT_TIER": "plain"},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_PRESS_BUTTON"}])],
            expect=ScenarioExpect(final_state={"ST_VERDICT_TIER": "noted"}, events_include=[]),
        )
        with self.assertRaises(OrchestratorError) as ctx_st:
            validate_scenarios([bad_st], sys4, self.contract)
        self.assertEqual(ctx_st.exception.code, "ERR_SCENARIO_INVALID")
        self.assertIn("ST_VERDICT_TIER", ctx_st.exception.details.get("foreign_states", []))

        # 使用推导可读状态 + 空 events_include 的合法场景应通过
        good_sc = ScenarioSpec(
            scenario_id="SYS004-VALID",
            req_id="SYS-004",
            covers=["SYS-004-AC1"],
            initial_state={"ST_SE_STATE": "playing", "ST_REWRITE_WINDOW_OPEN": True},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_PRESS_BUTTON"}])],
            expect=ScenarioExpect(
                final_state={"ST_SE_STATE": "won", "ST_REWRITE_WINDOW_OPEN": False},
                events_include=[],
                events_exclude=["EVT_REWRITE_WINDOW_OPENED"],
            ),
        )
        validate_scenarios([good_sc], sys4, self.contract)

    def test_pack_task_context_matches_task_owned_contract_symbols(self) -> None:
        for rid, sys_item in self.systems.items():
            syms = task_owned_contract_symbols(sys_item, self.contract)
            task = TaskRecord(
                task_id=rid,
                title=sys_item.title,
                kind=TaskKind.SYS,
                req_id=rid,
                dev_stage="DEV_STAGE_2",
                role="ROLE_SYS_DEV",
                writable_paths=[f"game/src/systems/{rid.lower()}/"],
            )
            self.session.tasks[rid] = task
            valid_sc = {
                "schema_version": "scenario/v1",
                "scenario_id": f"{rid}-SC01",
                "req_id": rid,
                "covers": [f"{rid}-AC1"],
                "initial_state": {syms["states"][0]: "a"},
                "steps": [{"frame": 1, "actions": [{"input": syms["inputs"][0]}]}],
                "expect": {"final_state": {syms["states"][0]: "b"}, "events_include": list(syms["events"][:1])},
            }
            ctx = pack_task_context(self.session, self.bundle, task, scenario_payloads=[valid_sc])
            sec = ctx["state_event_contract"]
            self.assertEqual([i["id"] for i in sec["inputs"]], syms["inputs"], rid)
            self.assertEqual([s["id"] for s in sec["states"]], syms["states"], rid)
            self.assertEqual([e["id"] for e in sec["events"]], syms["context_events"], rid)
            req_sc_inputs = ctx["output_contract"].get("required_scenario_inputs") or []
            self.assertTrue(set(req_sc_inputs).issubset(set(syms["inputs"])), rid)


if __name__ == "__main__":
    unittest.main()

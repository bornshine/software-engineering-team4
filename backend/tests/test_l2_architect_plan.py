from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.errors import WorkbenchError
from app.models.l2 import L2GateEngineRequest, L2OpenAdjudicationRequest
from test_l2_pipeline import _build_env


class ArchitectStubLLM:
    def __init__(self, architect_payloads: list[dict[str, Any]]) -> None:
        self.architect_payloads = list(architect_payloads)
        self.calls: list[dict[str, Any]] = []

    async def invoke_structured(self, slot: str, **kwargs: Any) -> Any:
        self.calls.append({"slot": slot, **kwargs})
        if slot == "architect":
            if not self.architect_payloads:
                raise AssertionError("architect called more times than expected")
            return self.architect_payloads.pop(0), {
                "model_id": "arch-real",
                "family": "family_arch",
            }
        if slot == "independent_qa":
            schema = kwargs.get("schema")
            payload = {
                "scenarios": [
                    {
                        "scenario_id": "scn_core",
                        "title": "核心弹射可玩",
                        "target_req_ids": ["REQ_SYS_01"],
                        "steps": ["启动游戏并完成一次弹射"],
                        "assertions": [
                            "score >= 10",
                            "error_count <= 0",
                        ],
                        "forbidden_events": ["控制台报错"],
                    }
                ]
            }
            return (
                schema.model_validate(payload) if schema is not None else payload,
                {"model_id": "qa-real", "family": "family_qa"},
            )
        if slot == "content_design":
            schema = kwargs.get("schema")
            payload = {
                "interaction_copy": [
                    {"key": "start_cta", "text": "开始游戏", "context": "开局按钮"},
                ]
            }
            return (
                schema.model_validate(payload) if schema is not None else payload,
                {"model_id": "copy-real", "family": "family_copy"},
            )
        raise AssertionError(f"Unexpected slot: {slot}")


def _valid_architect_payload() -> dict[str, Any]:
    return {
        "rationale": "按核心闭环、星空舞台、结算展示拆成三个垂直切片。",
        "slices": [
            {
                "node_id": "grp_pilot_slice",
                "title": "核心弹射闭环",
                "kind": "pilot_slice",
                "module_ids": ["core_loop"],
                "req_ids": ["REQ_SYS_01", "REQ_ART_01", "REQ_AUD_01"],
                "highlight_anchor_id": "anc_core",
                "depends_on": [],
            },
            {
                "node_id": "grp_feature_stage",
                "title": "星空舞台扩展",
                "kind": "feature_slice",
                "module_ids": ["visual_stage"],
                "req_ids": ["REQ_SYS_02"],
                "highlight_anchor_id": "anc_visual",
                "depends_on": ["grp_pilot_slice"],
            },
            {
                "node_id": "grp_feature_ending",
                "title": "结算与重开展示",
                "kind": "feature_slice",
                "module_ids": ["ending_gallery"],
                "req_ids": ["REQ_SYS_03"],
                "highlight_anchor_id": "anc_ending",
                "depends_on": ["grp_pilot_slice"],
            },
        ],
    }


@pytest.mark.asyncio
async def test_real_mode_architect_ai_plans_vertical_slice_dag_with_0token_expansion(
    tmp_path: Path,
) -> None:
    llm = ArchitectStubLLM([_valid_architect_payload()])
    pid, engine, projects, _l1, _settings = _build_env(
        tmp_path, execution_mode="real", llm_client=llm
    )
    engine.handshake_from_l1(pid)
    engine.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    state = await engine.generate_plan(pid)

    assert state.status == "AWAITING_PLAN_APPROVAL"
    node_map = {n.node_id: n for n in state.nodes}
    assert {"grp_foundation", "grp_pilot_slice", "grp_feature_stage", "grp_feature_ending", "grp_integration", "grp_final_release"} <= set(node_map)
    pilot = node_map["grp_pilot_slice"]
    assert pilot.kind == "pilot_slice"
    assert pilot.highlight_anchor_id == "anc_core"
    assert {t.discipline for t in pilot.tasks} == {"system", "art", "audio", "narrative"}
    assert node_map["grp_feature_stage"].kind == "feature_slice"
    assert node_map["grp_feature_stage"].highlight_anchor_id == "anc_visual"
    edge_pairs = {(e.source, e.target) for e in state.edges}
    assert ("grp_foundation", "grp_pilot_slice") in edge_pairs
    assert ("grp_pilot_slice", "grp_feature_stage") in edge_pairs
    assert ("grp_feature_stage", "grp_integration") in edge_pairs
    architect_calls = [c for c in llm.calls if c["slot"] == "architect"]
    assert architect_calls and architect_calls[0]["schema"].__name__ == "_PlanDAGLLMOutput"
    assert "【上一轮拆图未通过 0-Token 校验" not in architect_calls[0]["user_prompt"]
    # Every node receives its task-scoped minimal context from L2's trimmer.
    pkg = engine.build_wave_task_package(pid, "grp_pilot_slice")
    for task in pkg.tasks:
        assert isinstance(task.minimal_context, dict)
        assert task.minimal_context
        assert task.minimal_context["digest"] == pkg.slice_contract["digest"]
        clause_texts = " ".join(
            c["text"] for c in task.minimal_context["acceptance_clauses"]
        )
        if task.discipline == "system":
            assert "弹射与计分" not in clause_texts
            assert task.minimal_context["acceptance_clauses"]


@pytest.mark.asyncio
async def test_architect_invalid_plan_is_repaired_with_validation_feedback(
    tmp_path: Path,
) -> None:
    bad = _valid_architect_payload()
    # Drop one requirement + mis-map pilot anchor -> 0-Token validation must reject.
    bad["slices"][0]["highlight_anchor_id"] = "anc_visual"
    bad["slices"][2]["req_ids"] = []
    llm = ArchitectStubLLM([bad, _valid_architect_payload()])
    pid, engine, projects, _l1, _settings = _build_env(
        tmp_path, execution_mode="real", llm_client=llm
    )
    engine.handshake_from_l1(pid)
    engine.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    state = await engine.generate_plan(pid)
    assert state.status == "AWAITING_PLAN_APPROVAL"
    architect_calls = [c for c in llm.calls if c["slot"] == "architect"]
    assert len(architect_calls) == 2
    assert "上一轮拆图未通过 0-Token 校验" in architect_calls[1]["user_prompt"]
    assert "REQ_SYS_03" in architect_calls[1]["user_prompt"]
    assert "anc_core" in architect_calls[1]["user_prompt"]
    _, _, l2_after, _ = projects.load_all(pid)
    # L2 did not inject synthetic foundation/final nodes through the AI payload.
    assert all(n.kind in {"foundation", "pilot_slice", "feature_slice", "integration_check", "final_release"} for n in l2_after.nodes)


@pytest.mark.asyncio
async def test_architect_never_silently_falls_back_and_fails_loudly_after_retries(
    tmp_path: Path,
) -> None:
    bad = _valid_architect_payload()
    bad["slices"] = []
    llm = ArchitectStubLLM([bad, bad, bad])
    pid, engine, _projects, _l1, _settings = _build_env(
        tmp_path, execution_mode="real", llm_client=llm
    )
    engine.handshake_from_l1(pid)
    engine.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    with pytest.raises(WorkbenchError) as exc_info:
        await engine.generate_plan(pid)
    assert exc_info.value.envelope.code == "L2_PLAN_INVALID"
    assert len([c for c in llm.calls if c["slot"] == "architect"]) == 3


class AdjudicationArchitectStubLLM:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def invoke_structured(self, slot: str, **kwargs: Any) -> Any:
        self.calls.append({"slot": slot, **kwargs})
        schema = kwargs.get("schema")
        name = getattr(schema, "__name__", "")
        if slot == "architect" and name == "_PlanDAGLLMOutput":
            return schema.model_validate(_valid_architect_payload()), {
                "model_id": "arch-real",
                "family": "family_arch",
            }
        if slot == "architect" and name == "_AdjudicationPlanLLMOutput":
            adjudication_calls = [
                c for c in self.calls
                if getattr(c.get("schema"), "__name__", "") == "_AdjudicationPlanLLMOutput"
            ]
            if len(adjudication_calls) == 1:
                # First round is rejected by 0-Token validation (missing B plan).
                return schema.model_validate(
                    {
                        "rationale": "初稿",
                        "options": [
                            {
                                "option_id": "A_workaround",
                                "title": "AI 方案 A",
                                "description": "沿用现有参数绕行",
                                "tradeoff_note": "少改但效果有限",
                                "keeps": "已合流切片",
                                "loses": "部分诉求",
                            }
                        ],
                        "cut_node_ids": [],
                    }
                ), {"model_id": "arch-real", "family": "family_arch"}
            return schema.model_validate(
                {
                    "rationale": "架构师根据当前态势生成三套时间账单方案",
                    "options": [
                        {
                            "option_id": "A_workaround",
                            "title": "AI 方案 A · 保工期绕行",
                            "description": "不改策划案，用现有参数逼近",
                            "tradeoff_note": "改动最小但效果有限",
                            "keeps": "全部已合流成果",
                            "loses": "部分理想效果",
                        },
                        {
                            "option_id": "B_revise_spec",
                            "title": "AI 方案 B · 受控改案",
                            "description": "受控升版并仅重做受影响切片",
                            "tradeoff_note": "满足诉求但增加返工",
                            "keeps": "未受影响的已合流切片",
                            "loses": "额外返工时间",
                        },
                        {
                            "option_id": "C_scope_tradeoff",
                            "title": "AI 方案 C · 置换减重",
                            "description": "采纳修改并裁剪非核心支线",
                            "tradeoff_note": "保住总期但减少扩展范围",
                            "keeps": "核心交付与总时间预算",
                            "loses": "非核心扩展切片",
                        },
                    ],
                    "cut_node_ids": ["grp_feature_ending"],
                }
            ), {"model_id": "arch-real", "family": "family_arch"}
        if slot == "independent_qa":
            return schema.model_validate(
                {
                    "scenarios": [
                        {
                            "scenario_id": "scn_core",
                            "title": "核心弹射可玩",
                            "target_req_ids": ["REQ_SYS_01"],
                            "steps": ["启动游戏并完成一次弹射"],
                            "assertions": ["score >= 10", "error_count <= 0"],
                            "forbidden_events": ["控制台报错"],
                        }
                    ]
                }
            ), {"model_id": "qa-real", "family": "family_qa"}
        if slot == "content_design" and name == "_UiCopyFinalizeLLMOutput":
            return schema.model_validate(
                {
                    "interaction_copy": [
                        {"key": "start_cta", "text": "开始游戏", "context": "开局按钮"}
                    ]
                }
            ), {"model_id": "copy-real", "family": "family_copy"}
        raise AssertionError(f"Unexpected slot/schema: {slot}/{name}")


@pytest.mark.asyncio
async def test_real_mode_adjudication_plans_are_generated_by_architect_ai(
    tmp_path: Path,
) -> None:
    llm = AdjudicationArchitectStubLLM()
    pid, engine, projects, _l1, _settings = _build_env(
        tmp_path, execution_mode="real", llm_client=llm
    )
    engine.handshake_from_l1(pid)
    engine.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    plan = await engine.generate_plan(pid)
    # This test offers the architect one optional leaf. Human-highlighted
    # slices in the standard fixture are all marked core by the planner.
    next(node for node in plan.nodes if node.node_id == "grp_feature_ending").is_core = False
    projects.save_l2(pid, plan)
    state = await engine.open_adjudication(
        pid,
        L2OpenAdjudicationRequest(
            title="范围变更裁决",
            problem_statement="需要修订策划案并评估三套带时间账单的方案",
            target_group_id="grp_feature_stage",
        ),
    )
    assert state.status == "AWAITING_ADJUDICATION"
    case = next(c for c in state.adjudication_cases if c.status == "open")
    by_id = {o.option_id: o for o in case.options}
    assert {"A_workaround", "B_revise_spec", "C_scope_tradeoff"} <= set(by_id)
    assert by_id["A_workaround"].title == "方案 A · 按现行策划重做"
    assert by_id["B_revise_spec"].keeps == "未受影响的已合流切片"
    assert by_id["C_scope_tradeoff"].cut_node_ids == ["grp_feature_ending"]
    assert "方案 B 的受控修订" in by_id["C_scope_tradeoff"].description
    adjudication_calls = [
        c for c in llm.calls
        if getattr(c.get("schema"), "__name__", "") == "_AdjudicationPlanLLMOutput"
    ]
    assert len(adjudication_calls) == 2
    assert "上一轮裁决方案未通过 0-Token 校验" in adjudication_calls[1]["user_prompt"]

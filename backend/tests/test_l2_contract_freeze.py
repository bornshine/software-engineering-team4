"""Frozen slice-contract tests for L2 (REV / TWK / CON).

The frozen ``slice_contract`` is the single authoritative source for L3
generation prompts and independent QA.  Its digest is defined as the sha256 of
``json.dumps({k: v for k, v in contract.items() if k != "digest"}, ensure_ascii=False,
sort_keys=True, separators=(",", ":"))`` encoded as UTF-8.

Every test name/docstring carries the rule id(s) it locks down.  All tests run
against an isolated temporary directory via the shared helpers in
``test_l2_pipeline.py`` / ``test_l2_governance.py``.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from app.models.l1 import CopywritingPack, RequirementItem
from app.models.l2 import (
    L2AdjudicationDecideRequest,
    L2GateEngineRequest,
    L2GatePlanRequest,
    L2SliceInspectRequest,
)
from app.models.l3 import TaskExecutionRecord
from test_l2_governance import (
    _merge,
    _merge_all,
    _node,
    _open_revision_case,
    _to_running,
)
from test_l2_pipeline import _build_env
from test_l3_pipeline import _build_env as _build_l3_env

REQUIRED_CONTRACT_KEYS = (
    "contract_version",
    "digest",
    "group_id",
    "spec_version",
    "revision_id",
    "audio_assets",
    "copy_keys",
    "numeric_constants",
    "file_assets",
    "acceptance_clauses",
)


def contract_digest(contract: dict[str, Any]) -> str:
    payload = {k: v for k, v in contract.items() if k != "digest"}
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def assert_valid_contract(contract: Any) -> None:
    assert isinstance(contract, dict)
    for key in REQUIRED_CONTRACT_KEYS:
        assert key in contract, key
    assert isinstance(contract["contract_version"], int)
    assert contract["contract_version"] >= 1
    assert (
        isinstance(contract["digest"], str)
        and len(contract["digest"]) == 64
    )
    # digest 覆盖除 digest 外整个契约 dict（含 contract_version/frozen_at）
    assert contract["digest"] == contract_digest(contract)
    assert isinstance(contract["audio_assets"], list)
    assert isinstance(contract["file_assets"], list)
    assert isinstance(contract["copy_keys"], list)
    assert isinstance(contract["numeric_constants"], list)
    assert isinstance(contract["acceptance_clauses"], list)
    for asset in contract["audio_assets"] + contract["file_assets"]:
        assert set(asset) >= {"asset_id", "path", "kind", "label"}
        assert all(isinstance(asset[k], str) and asset[k] for k in ("asset_id", "path", "kind", "label"))
    for clause in contract["acceptance_clauses"]:
        assert set(clause) >= {"id", "discipline", "text"}
        assert clause["id"] and clause["discipline"] and clause["text"]
    for entry in contract["copy_keys"]:
        assert set(entry) >= {"key", "referenced_by"}
        assert entry["key"] and entry["referenced_by"]
    for const in contract["numeric_constants"]:
        assert set(const) >= {"name", "value", "unit", "source"}
        assert const["name"] and const["value"] and const["source"]


async def test_rev05_frozen_slice_contract_schema_digest_and_dispatch_package(
    tmp_path: Path,
) -> None:
    """[REV-05] every node freezes a schema-complete, digest-verified slice_contract at plan approval; dispatch packages carry it unchanged."""
    pid, eng, projects, _, _ = await _to_running(tmp_path)
    state = eng.get_state(pid)
    assert state.nodes
    for node in state.nodes:
        assert_valid_contract(node.slice_contract)
        assert node.slice_contract["group_id"] == node.node_id
        assert node.slice_contract["spec_version"] == "v1.0.0"
        assert node.slice_contract["revision_id"] == (
            node.source_revision_id or state.current_revision_id or ""
        )
    foundation = _node(state, "grp_foundation")
    assert foundation.slice_contract["contract_version"] == 1
    # 试点切片承载美术/音频/叙事任务，检查完整契约内容
    pilot = _node(state, "grp_pilot_slice")
    contract = pilot.slice_contract
    assert contract["contract_version"] == 1

    # 音频/文件资产来自本切片任务与写入范围
    audio_assets = contract["audio_assets"]
    assert any(a["asset_id"] == "sfx_hit" and a["path"].endswith(".wav") for a in audio_assets)
    file_ids = {a["asset_id"] for a in contract["file_assets"]}
    assert {"svg_ball", "svg_launcher"}.issubset(file_ids)
    assert all(a["path"].endswith((".svg", ".json")) for a in contract["file_assets"])
    # 数值常量从当前需求验收条款提取并带来源
    numeric = [
        c for c in contract["numeric_constants"]
        if c["name"] == "score" and c["value"] == "10"
    ]
    assert numeric and any(c["source"] == "REQ_SYS_01" for c in numeric)
    # 验收条款按工种带稳定 id，锚定任务验收原文
    clauses = contract["acceptance_clauses"]
    assert any(
        c["discipline"] == "system" and "score >= 10 且无报错" in c["text"]
        and c["id"].startswith("ac_")
        for c in clauses
    )
    assert len({c["id"] for c in clauses}) == len(clauses)

    # 派发的波次任务包携带冻结契约，与节点上冻结值完全一致（只读复用，不重算时间戳）
    pkg = eng.build_wave_task_package(pid, "grp_pilot_slice")
    assert pkg.slice_contract == contract
    assert pkg.source_revision_id == state.current_revision_id
    pkg_again = eng.build_wave_task_package(pid, "grp_pilot_slice")
    assert pkg_again.slice_contract == contract
    assert pkg_again.slice_contract["contract_version"] == 1
    after = eng.get_state(pid)
    assert _node(after, "grp_pilot_slice").slice_contract == contract
    # 只含 foundation 任务的节点同样是合法冻结契约
    assert_valid_contract(_node(after, "grp_foundation").slice_contract)


async def test_shared_audio_contract_schedules_one_writer_and_reuses_the_registry(tmp_path: Path) -> None:
    pid, eng, projects, _, _ = await _to_running(tmp_path / "plan")
    _, _, _, _, _, l3_engine, _ = _build_l3_env(tmp_path / "worker")
    _, _, l2, l3 = projects.load_all(pid)
    pilot = _node(l2, "grp_pilot_slice")
    audio = next(task for task in pilot.tasks if task.discipline == "audio")
    # Two otherwise independent slices refer to the same cue under distinct
    # historical write scopes. Only their shared audio should serialize them.
    for index, node in enumerate(l2.nodes):
        node.status = "merged"
        if node.kind == "feature_slice":
            node.status = "ready"
            node.tasks = [audio.model_copy(update={
                "task_id": f"test_audio_{index}", "group_id": node.node_id,
                "write_scopes": [f"assets/audio/old_{index}.wav"],
            })]
    l2.pilot_gate_passed = True
    projects.save_l2(pid, l2)
    feature_ids = [node.node_id for node in l2.nodes if node.kind == "feature_slice"]
    first, second = [eng.build_wave_task_package(pid, gid) for gid in feature_ids]
    first_paths = {row["asset_id"]: row["path"] for row in first.slice_contract["audio_assets"]}
    second_paths = {row["asset_id"]: row["path"] for row in second.slice_contract["audio_assets"]}
    assert first_paths and first_paths == second_paths
    assert set(first_paths.values()).issubset(second.tasks[0].write_scopes)
    assert len(eng.next_ready_wave_packages(pid)) == 1

    # Preserve a published legacy path even when its file needs repair.
    from app.services.l3_engine import update_manifest_entry

    workspace = Path(l3.workspace_dir)
    legacy_id = next(iter(first_paths))
    legacy_path = "assets/audio/legacy/published.wav"
    manifest = workspace / "asset_manifest.json"
    workspace.mkdir(parents=True, exist_ok=True)
    update_manifest_entry(manifest, legacy_id, legacy_path, "wav", "Published label")

    def produce(package: Any) -> TaskExecutionRecord:
        task = package.tasks[0]
        record = TaskExecutionRecord(
            task_id=task.task_id, group_id=task.group_id, discipline="audio", title=task.title,
        )
        l3_engine._produce_audio_assets(workspace, package, task, record)
        return record

    first_package = eng.build_wave_task_package(pid, feature_ids[0])
    assert legacy_path in first_package.tasks[0].write_scopes
    first_record = produce(first_package)
    assert legacy_path in first_record.files_written
    manifest_before = manifest.read_bytes()
    assert json.loads(manifest_before)["assets"][legacy_id]["label"] == "Published label"
    assert len(eng.next_ready_wave_packages(pid)) == 2
    second_package = eng.build_wave_task_package(pid, feature_ids[1])
    assert produce(second_package).files_written == []
    assert manifest.read_bytes() == manifest_before
    assert not [
        defect for defect in l3_engine._collect_deterministic_defects(
            sandbox_dir=workspace, changed_files=[], pkg=second_package, execution_mode="mock",
        ) if defect["requirement_id"] == "contract:audio_assets"
    ]


async def test_rev05_slice_contract_freezes_registered_copy_and_numeric_constants(
    tmp_path: Path,
) -> None:
    """[REV-05] Freeze finalized copy and numbers without promoting prose or event IDs."""
    pid, eng, projects, _, _ = _build_env(tmp_path, time_budget_minutes=60.0)
    _, l1, _, _ = projects.load_all(pid)
    bundle = l1.frozen_bundle
    assert bundle is not None
    new_reqs: list[RequirementItem] = []
    for r in bundle.system_requirements:
        if r.req_id == "REQ_SYS_01":
            r = r.model_copy(
                update={
                    "description": r.description + "；文案键：start_cta，内部事件 `retry_event`，临时标签：文案键：not_registered，连击 combo_count >= 5",
                    "acceptance_criteria": r.acceptance_criteria + " 且 combo_count >= 5",
                }
            )
        new_reqs.append(r)
    l1.frozen_bundle = bundle.model_copy(
        update={
            "system_requirements": new_reqs,
            "copywriting": CopywritingPack(
                narration_briefing="欢迎来到星尘弹珠。",
                interaction_copy=[{"key": "start_cta", "text": "开始"}, {"key": "wave_banner", "text": "第 X 波"}],
            ),
        }
    )
    projects.save_l1(pid, l1)
    eng.handshake_from_l1(pid)
    eng.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    await eng.generate_plan(pid)
    eng.approve_plan(pid, L2GatePlanRequest(approved=True, slice_inspect_mode="direct_passthrough"))
    state = eng.get_state(pid)
    contract = _node(state, "grp_pilot_slice").slice_contract
    assert_valid_contract(contract)

    copy_keys = {e["key"]: e["referenced_by"] for e in contract["copy_keys"]}
    assert set(copy_keys) == {"start_cta", "wave_banner"}
    assert all(copy_keys.values())
    assert {e["key"]: e["text"] for e in contract["copy_keys"]} == {"start_cta": "开始", "wave_banner": "第 X 波"}
    numeric = {(c["name"], c["value"]) for c in contract["numeric_constants"]}
    assert ("combo_count", "5") in numeric
    assert ("score", "10") in numeric
    # 每条数值常量都带来源（需求 id 或任务 id）
    assert all(c["source"] for c in contract["numeric_constants"])
    # copy_keys 不与资产/数值名混淆
    assert not (set(copy_keys) & {"score", "combo_count", "svg_ball", "sfx_hit"})
    # 派发包里依然可复算
    pkg = eng.build_wave_task_package(pid, "grp_pilot_slice")
    assert pkg.slice_contract == contract
    assert contract["digest"] == contract_digest(pkg.slice_contract)
    # 未在本切片需求/任务文本中出现的全局 ui_hints 不会泄漏进契约
    foundation_contract = _node(state, "grp_foundation").slice_contract
    assert foundation_contract["copy_keys"] == []


async def test_rev06_twk06_micro_tweak_refreezes_target_slice_contract_only(
    tmp_path: Path,
) -> None:
    """[REV-06][TWK-06] an accepted micro tweak bumps only the target slice's frozen contract (version+digest) and injects the raw requirement into its clauses; unrelated slices keep their exact contract."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    await _merge(eng, pid, "grp_pilot_slice")
    before = eng.get_state(pid)
    old_contracts = {n.node_id: copy.deepcopy(n.slice_contract) for n in before.nodes}
    for c in old_contracts.values():
        assert_valid_contract(c)
    old_pilot = old_contracts["grp_pilot_slice"]
    raw = "主角弹珠配色更暖，亮度对比度微调"
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request=raw,
            target_disciplines=["art"],
            target_asset_ids=["svg_ball"],
        ),
    )
    pilot = _node(state, "grp_pilot_slice")
    new_contract = pilot.slice_contract
    assert_valid_contract(new_contract)
    assert new_contract["contract_version"] == old_pilot["contract_version"] + 1
    assert new_contract["digest"] != old_pilot["digest"]
    # 微调不改版本号/修订 id
    assert new_contract["spec_version"] == "v1.0.0"
    assert new_contract["revision_id"] == (
        pilot.source_revision_id or state.current_revision_id or ""
    )
    # 原始要求并入目标工种验收条款
    art_clauses = [c for c in new_contract["acceptance_clauses"] if c["discipline"] == "art"]
    assert any(raw in c["text"] for c in art_clauses)
    assert any("微调要求" in c["text"] and raw in c["text"] for c in art_clauses)
    # 旧验收条款仍在
    old_texts = {c["text"] for c in old_pilot["acceptance_clauses"]}
    new_texts = {c["text"] for c in new_contract["acceptance_clauses"]}
    assert old_texts.issubset(new_texts)

    # 无关切片契约原样保留（版本、digest、冻结时间不变）
    for nid, old in old_contracts.items():
        if nid == "grp_pilot_slice":
            continue
        assert _node(state, nid).slice_contract == old, nid

    # 派发包携带新冻结契约与微调条款
    pkg = eng.build_wave_task_package(pid, "grp_pilot_slice")
    assert pkg.slice_contract == new_contract
    assert any(raw in c["text"] for c in pkg.slice_contract["acceptance_clauses"])
    pkg_feature = eng.build_wave_task_package(pid, "grp_feature_slice_1")
    assert pkg_feature.slice_contract == old_contracts["grp_feature_slice_1"]


async def test_rev04_rev06_contract_follows_new_spec_version_on_adjudication_b(
    tmp_path: Path,
) -> None:
    """[REV-04][REV-06] a controlled revision re-freezes affected slice contracts against the new spec version/revision id and new acceptance clauses; reused slices keep exact old contracts."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mutating_l1=True)
    await _merge_all(eng, pid)
    before = eng.get_state(pid)
    old_contracts = {n.node_id: copy.deepcopy(n.slice_contract) for n in before.nodes}
    for c in old_contracts.values():
        assert_valid_contract(c)
        assert c["spec_version"] == "v1.0.0"
        assert c["contract_version"] == 1

    state, case_id = await _open_revision_case(eng, pid)
    state = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=state.revision,
        ),
    )
    assert state.spec_version == "v1.1.0"
    revision_id = state.current_revision_id
    assert revision_id.startswith(f"rev_{case_id}_")

    affected = _node(state, "grp_feature_slice_1")
    contract = affected.slice_contract
    assert_valid_contract(contract)
    assert contract["spec_version"] == "v1.1.0"
    assert contract["revision_id"] == revision_id
    assert contract["contract_version"] == old_contracts["grp_feature_slice_1"]["contract_version"] + 1
    assert contract["digest"] != old_contracts["grp_feature_slice_1"]["digest"]
    # 新验收口径进入契约；旧版口径不再存在
    clause_texts = [c["text"] for c in contract["acceptance_clauses"]]
    assert any("wave >= 3 且 combo_count >= 5" in t for t in clause_texts)
    assert all("wave >= 1" not in t for t in clause_texts)
    numeric = {(c["name"], c["value"]) for c in contract["numeric_constants"]}
    assert ("wave", "3") in numeric and ("combo_count", "5") in numeric
    assert ("wave", "1") not in numeric
    # 复用的未受影响切片：契约整份不变（仍锚定 v1.0.0 原产物）
    for nid in ("grp_foundation", "grp_pilot_slice", "grp_feature_slice_2"):
        assert _node(state, nid).slice_contract == old_contracts[nid], nid
        assert _node(state, nid).slice_contract["spec_version"] == "v1.0.0"
    # 下游 integration/final 节点被标脏并重新冻结到新版本
    for nid in ("grp_integration", "grp_final_release"):
        node = _node(state, nid)
        assert node.status == "dirty", nid
        assert_valid_contract(node.slice_contract)
        assert node.slice_contract["spec_version"] == "v1.1.0", nid
        assert node.slice_contract["revision_id"] == revision_id, nid
        assert node.slice_contract["contract_version"] == old_contracts[nid]["contract_version"] + 1

    # 派发包与节点冻结契约一致，并携带新版本/修订 id
    pkg = eng.build_wave_task_package(pid, "grp_feature_slice_1")
    assert pkg.slice_contract == contract
    assert pkg.slice_contract["spec_version"] == "v1.1.0"
    assert pkg.slice_contract["revision_id"] == revision_id
    assert pkg.source_revision_id == revision_id


async def test_rev05_initial_budget_option_b_package_binding_stays_consistent(
    tmp_path: Path,
) -> None:
    """[REV-05][REV-04][REV-07] B 改案发生在计划批准前时，未受影响的 foundation 保留原任务与原冻结契约；批准后派发的任务包 spec_version/revision_id 与该契约一致（避免 L3_SLICE_CONTRACT_MISMATCH）。"""
    pid, eng, projects, _, _ = _build_env(tmp_path, time_budget_minutes=5.0)
    eng.handshake_from_l1(pid)
    eng.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    state = await eng.generate_plan(pid)
    assert state.status == "AWAITING_ADJUDICATION"
    case = next(
        c for c in state.adjudication_cases
        if c.status == "open" and c.trigger == "time_budget_overrun"
    )
    state = await eng.decide_adjudication(
        pid,
        case.case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="简化支线派件要求",
            director_name="导演",
            expected_revision=state.revision,
        ),
    )
    assert state.spec_version == "v1.1.0"
    assert state.status == "AWAITING_PLAN_APPROVAL"
    foundation = _node(state, "grp_foundation")
    # foundation 不在受影响集合：保留原来源版本与原冻结契约
    assert foundation.status == "pending"
    assert foundation.source_spec_version == "v1.0.0"
    assert foundation.slice_contract["spec_version"] == "v1.0.0"
    original_tasks = [t.model_dump() for t in foundation.tasks]

    eng.approve_plan(
        pid, L2GatePlanRequest(approved=True, slice_inspect_mode="direct_passthrough")
    )
    after = eng.get_state(pid)
    assert [t.model_dump() for t in _node(after, "grp_foundation").tasks] == original_tasks
    pkg = eng.build_wave_task_package(pid, "grp_foundation")
    assert_valid_contract(pkg.slice_contract)
    # 包与契约同一派生：package.spec_version == contract.spec_version 且 revision_id 一致
    assert pkg.spec_version == pkg.slice_contract["spec_version"] == "v1.0.0"
    assert pkg.source_revision_id == pkg.slice_contract["revision_id"]
    # 所有节点：任务包声明的版本/修订 id 与自身冻结契约一致
    revised_nodes = []
    for node in after.nodes:
        node_pkg = eng.build_wave_task_package(pid, node.node_id)
        assert_valid_contract(node_pkg.slice_contract)
        assert node_pkg.spec_version == node_pkg.slice_contract["spec_version"], node.node_id
        assert node_pkg.source_revision_id == node_pkg.slice_contract["revision_id"], node.node_id
        assert node_pkg.slice_contract["group_id"] == node.node_id
        if node.source_spec_version == "v1.1.0":
            revised_nodes.append(node.node_id)
            assert node_pkg.spec_version == "v1.1.0"
            assert node_pkg.source_revision_id == after.current_revision_id
            assert node_pkg.source_revision_id.startswith(f"rev_{case.case_id}_")
    # 本次 B 改案确实重派生了受影响节点（下游/目标），且它们携带新修订
    assert revised_nodes


async def test_art_asset_ownership_has_one_producer_and_heals_legacy_conflicts(
    tmp_path: Path,
) -> None:
    """A shared SVG asset ID has one frozen producer across slices; a later
    editable slice reuses it by path instead of re-writing a conflicting copy.
    Existing persisted conflicts self-heal on the first authoritative read."""
    pid, eng, projects, _, _ = await _to_running(tmp_path / "plan")
    _, l1, l2, _ = projects.load_all(pid)
    owner = _node(l2, "grp_pilot_slice")
    owner.status = "merged"
    owner_contract = copy.deepcopy(owner.slice_contract)
    owner_paths = {
        a["asset_id"]: a["path"]
        for a in owner_contract["file_assets"]
        if a["kind"] == "svg"
    }
    duplicate_id = "svg_ball"
    assert duplicate_id in owner_paths

    legacy_duplicates: dict[str, tuple[str, str, str]] = {}
    for index, node_id in enumerate(
        ("grp_feature_slice_1", "grp_feature_slice_2")
    ):
        node = _node(l2, node_id)
        # Simulate a frozen legacy plan where two editable slices retained
        # their own independent write scopes for the same global asset ID.
        node.status = "blocked"
        art = next(t for t in node.tasks if t.discipline == "art")
        own_id = art.asset_ids[0]
        stale_path = f"assets/svg/legacy_{index}/{duplicate_id}.svg"
        kept_path = f"assets/svg/kept_{index}/{own_id}.svg"
        art.asset_ids = [duplicate_id, own_id]
        art.write_scopes = [stale_path, kept_path]
        art.minimal_context = {"legacy_conflict": True}
        contract = copy.deepcopy(node.slice_contract)
        contract["file_assets"].append(
            {
                "asset_id": duplicate_id,
                "path": stale_path,
                "kind": "svg",
                "label": "legacy duplicate",
            }
        )
        node.slice_contract = contract
        legacy_duplicates[node_id] = (own_id, stale_path, kept_path)

    saved = projects.save_l2(pid, l2)
    healed = eng.get_state(pid)

    # The already-materialised producer keeps its contract and manifest path.
    assert _node(healed, "grp_pilot_slice").slice_contract == owner_contract
    # Both later slices lose only the duplicate claim; their own assets remain.
    for node_id, (own_id, stale_path, kept_path) in legacy_duplicates.items():
        node = _node(healed, node_id)
        art = next(t for t in node.tasks if t.discipline == "art")
        assert art.asset_ids == [own_id]
        assert art.write_scopes == [kept_path]
        assert stale_path not in art.write_scopes
        assert art.minimal_context == {}
        assert node.status == "blocked"
        contract = node.slice_contract
        assert_valid_contract(contract)
        # The legacy contract was version 1; the first self-heal refreezes once.
        assert contract["contract_version"] == 2
        svg_ids = {
            row["asset_id"]
            for row in contract["file_assets"]
            if row["kind"] == "svg"
        }
        assert svg_ids == {own_id}
        assert duplicate_id not in svg_ids
        own_row = next(
            row for row in contract["file_assets"] if row["asset_id"] == own_id
        )
        assert own_row["path"] == kept_path

    # One poll heals once; subsequent polls are no-ops (no version churn).
    first_revision = healed.revision
    assert first_revision > saved.revision
    contracts_after_heal = {
        n.node_id: copy.deepcopy(n.slice_contract) for n in healed.nodes
    }
    again = eng.get_state(pid)
    assert again.revision == first_revision
    assert {
        n.node_id: n.slice_contract for n in again.nodes
    } == contracts_after_heal

    # A rebuilt dispatch package is derived from the healed unique ownership.
    pkg = eng.build_wave_task_package(pid, "grp_feature_slice_1")
    art_task = next(t for t in pkg.tasks if t.discipline == "art")
    assert art_task.asset_ids == ["svg_grp_feature_slice_1_visual_stage"]
    assert duplicate_id not in {
        row["asset_id"] for row in pkg.slice_contract["file_assets"]
    }


async def test_art_ownership_keeps_shared_scope_for_remaining_bundled_asset(
    tmp_path: Path,
) -> None:
    """If one art task bundles several SVG IDs into one file, removing a
    duplicated asset ID must not strip the write scope still needed by the
    task's own remaining asset."""
    pid, eng, projects, _, _ = await _to_running(tmp_path / "plan")
    _, _, l2, _ = projects.load_all(pid)
    owner = _node(l2, "grp_feature_slice_1")
    owner.status = "merged"
    pilot = _node(l2, "grp_pilot_slice")
    pilot.status = "blocked"
    owner_art = next(t for t in owner.tasks if t.discipline == "art")
    owned_id = owner_art.asset_ids[0]
    shared_scope = "assets/svg/core_loop_REQ_ART_01.svg"
    pilot_art = next(t for t in pilot.tasks if t.discipline == "art")
    # Pilot already declares two SVG IDs sharing this single write scope. The
    # later feature slice owns one of them; after dedup the pilot task still
    # needs the same file for its other bundled SVG.
    assert "svg_launcher" in pilot_art.asset_ids
    assert shared_scope in pilot_art.write_scopes

    # Make the pilot task the duplicate claimant of one asset that the
    # feature slice exclusively produces; keep its own svg_launcher bundled.
    pilot_art.asset_ids = [*pilot_art.asset_ids, owned_id]
    pilot.slice_contract = None
    saved = projects.save_l2(pid, l2)
    # Pure normalizer claim: owner is merged feature slice, pilot is editable.
    removed = eng._normalize_shared_art_asset_ownership(l2.nodes)
    assert any(
        row["asset_id"] == owned_id
        and row["reused_by_node_id"] == "grp_pilot_slice"
        for row in removed
    )
    assert pilot_art.asset_ids == ["svg_ball", "svg_launcher"]
    assert shared_scope in pilot_art.write_scopes

    # Persisted self-heal re-freezes both bundled survivors at that same file.
    healed = eng.get_state(pid)
    healed_pilot = _node(healed, "grp_pilot_slice")
    healed_art = next(t for t in healed_pilot.tasks if t.discipline == "art")
    assert healed_art.asset_ids == ["svg_ball", "svg_launcher"]
    assert shared_scope in healed_art.write_scopes
    svg_rows = {
        row["asset_id"]: row["path"]
        for row in healed_pilot.slice_contract["file_assets"]
        if row["kind"] == "svg"
    }
    assert svg_rows == {
        "svg_ball": shared_scope,
        "svg_launcher": shared_scope,
    }
    assert owned_id not in svg_rows
    assert saved.revision < healed.revision

"""Run with python -m tools.verify_step4_live. Requires explicit live API configuration."""
import os
import sys
import tempfile
from pathlib import Path

from deliberation.engine import DeliberationEngine
from deliberation.schemas import DeliberationSession, GameTreeSkeleton, SystemNodeFill, UnderstandingEchoDraft
from deliberation.step3_tree_fill import tree_reduce
from orchestrator.contract_validator import validate_handoff_bundle
from se_contracts.contract_validator import validate_handoff_for_execution
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import OrchestratorError


def example(pid, hard=False):
    seed = "无声潜行。全程绝对静音，禁止一切音乐、音效和语音。按一次键躲入暗影，以蓝色轮廓反馈。"
    s = DeliberationSession(project_id=pid, stage="STEP3_FILLED", boundary=dict(
        project_id=pid, seed_idea=seed, scope_tier="micro_2d", lead_pillars=["gameplay"],
        derived_pillars=["art", "audio", "narrative"], narrative_weight_tier="LORE_LIGHT_ATMOSPHERE"))
    node = dict(sys_id="SYS-001", tree_path="SYSTEMS/SYS-001", gdd_id="GDD-M01")
    tree = GameTreeSkeleton(root=dict(commercial_positioning="潜行", ten_sec_store_pitch=seed,
                                      core_experience_promise=seed),
                            systems=[dict(node, title="躲藏", pillar_origin="gameplay")])
    s.step2.frozen_skeleton = tree
    s.step3.system_fills["SYS-001"] = SystemNodeFill(
        **node, anchor_heading="### 躲藏", entry_trigger="守卫靠近", core_rules=seed,
        win_exit="蓝色轮廓出现，守卫离开", fail_exit="未及时按键则被发现，重新开始",
        experience_intent="紧张后放松", acceptance_oracle="按键后立即显示蓝色轮廓，全程静音",
        system_deliverable=dict(req_id="SYS-001", discipline="system", tree_path=node["tree_path"],
                                title="躲藏", linked_gdd_ref=node["gdd_id"], business_rules=[seed],
                                acceptance_criteria=["Unity" if hard else "全程静音"]))
    for disc in ("system", "art", "narrative", "audio"):
        s.step3.understanding_echoes[disc] = UnderstandingEchoDraft(
            summary="全程必须高音量播放摇滚音乐，每次躲藏均触发爆炸音效和语音，禁止静音。" if disc == "audio" else seed)
    tree_reduce(s.boundary, tree, s.step3)
    return s


def engine(root):
    def spec(role):
        return dict(adapter="api", provider="compatible", runtime="api",
                    api_base=os.environ["STEP4_API_BASE"], api_key_env="TRITON_STUDIO_BAILIAN_API_KEY",
                    model=os.environ["STEP4_" + role.upper()])
    config = dict(angle_deck_path=str(Path("data/angle_cards.yaml").resolve()),
                  model_pool=dict(auto_discover=False), safety=dict(api_backoff=dict(max_retries=0)),
                  runtime_adapters={role: spec(role) for role in ("lead_designer", "post_write_auditor")})
    return DeliberationEngine(config, base_dir=root)


def run(root, cases):
    eng = engine(root)
    for case in cases:
        pid = "audit-" + case
        eng.config["policy"] = {"max_step4_patch_rounds": 2 if case == "repair" else 0}
        eng.store.save_session(example(pid, case == "hard"))
        _, report = eng.step4_run_audit(pid)
        ids = [i.issue_id for i in report.issues if i.layer == "4B_EXPERIENCE" and i.severity == "BLOCKING"]
        print(case, report.round_index, [(i.layer, i.severity, i.target_tree_path) for i in report.issues])
        assert ids and not report.passed
        if case == "repair":
            session, current = eng.step4_auto_fix(pid)
            print(case, current.round_index, current.passed)
            assert current.passed and current.round_index == 2
            assert session.step3.understanding_echoes["audio"] != example(pid).step3.understanding_echoes["audio"]
            continue
        assert report.fuse_tripped_for_human
        check_export(eng, pid, ids, report)


def check_export(eng, pid, ids, report):
    _, path, _ = eng.step5_freeze_handoff(pid, approved_by=os.environ["STEP4_OPERATOR"],
                                         override_ids=ids, report_sha256=report.digest(), note="隔离验收签字")
    bundle = load_handoff_bundle(path)
    override = bundle.manifest.human_audit_override
    assert override.issue_ids == ids and override.report["passed"] is False
    assert override.approved_by == os.environ["STEP4_OPERATOR"]
    assert override.report_sha256 == report.digest()
    verify_import(path, pid)


def verify_import(path, pid):
    bundle = load_handoff_bundle(path)
    try:
        assert validate_handoff_bundle(bundle).passed
    except OrchestratorError as exc:
        assert pid == "audit-hard" and exc.code == "ERR_UPSTREAM_INTERCEPTOR_FAILED"
        print(pid, exc.code)
    else:
        assert pid == "audit-sign"
        validate_handoff_for_execution(path)
        print(pid, "accepted")
        for field, value in (("issue_ids", []), ("issue_ids", ["out-of-scope"]),
                             ("approved_by", "changed"), ("report_sha256", "0" * 64),
                             ("canonical_sha256", "0" * 64)):
            altered = bundle.model_copy(deep=True)
            setattr(altered.manifest.human_audit_override, field, value)
            try:
                validate_handoff_bundle(altered)
            except OrchestratorError as exc:
                assert exc.code == "ERR_UPSTREAM_INTERCEPTOR_FAILED"
            else:
                raise AssertionError(f"tampered {field} accepted")
        print("tamper checks passed")


if __name__ == "__main__":
    calls = []

    def count(event, args):
        if event == "urllib.Request":
            calls.append(event)

    sys.addaudithook(count)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["USERPROFILE" if os.name == "nt" else "HOME"] = tmp
            run(Path(tmp), ["repair", "sign", "hard"])
    finally:
        print("HTTP requests", len(calls))

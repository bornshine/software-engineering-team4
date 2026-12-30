"""Track 1A core regression tests: auto-derived release contract + expected_groups.

Covers:
1. No explicit total_release_contracts: HTML5 / Godot (custom state names)
   derive a valid ReleaseContract from authoritative frozen published_plan +
   G2 approved_scenario_files + project state_events.json (no game-specific
   state literals hard-coded).
2. Explicit total_release_contracts remain highest priority and fail-closed
   on plan/group/engine conflicts or malformed config.
3. No G2 approved scenarios -> never auto-approve (hard gate preserved).
4. expected_groups auto-initializes from published_plan when NULL; manual
   set_expected_groups override is never overwritten.
5. _completion_blockers always computes real missing/merged_count from
   total_packages even when RELEASE_CONTRACT_REQUIRED / approval blocker exists.
6. Read-only clone of proj-de635b published_plan + state_events derives a
   contract that passes full ReleaseContract validation.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from se_contracts.entry_contract import default_html_cases
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import IntegrationError
from se_contracts.release_plan import publish_plan
from se_contracts.schemas import TaskKind, TaskRecord
from se_contracts.write_scope import get_scenario_dir

from execution_plane.total_merger import (
    TotalMerger,
    derive_auto_release_contract,
    derive_godot_entry_cases,
)
from execution_plane.total_verify import ensure_bundle, ensure_session, ensure_task

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "auto-contract-fixture"
SPEC = "v1"


def _scenario_file(
    *,
    initial_phase: str = "IDLE",
    terminal_phase: str = "VICTORY",
    input_id: str = "IN_GO",
    mode: str = "press",
    pure_phase_initial: bool = True,
) -> str:
    return (
        "schema_version: scenario_bundle/v2\n"
        "req_id: SYS-001\n"
        f"spec_version: {SPEC}\n"
        "scenarios:\n"
        "- schema_version: scenario/v1\n"
        "  scenario_id: SYS-001-SC1\n"
        "  initial_state:\n"
        f"    ST_GAME_PHASE: {initial_phase}\n"
        + ("    ST_COUNTER: 0\n" if not pure_phase_initial else "")
        + "  steps:\n"
        "  - frame: 1\n"
        "    actions:\n"
        f"    - input: {input_id}\n"
        f"      mode: {mode}\n"
        "  expect:\n"
        "    final_state:\n"
        f"      ST_GAME_PHASE: {terminal_phase}\n"
    )


def _make_approved_plan(
    *,
    engine: str = "html5-web",
    include_approval: bool = True,
    scenario_files: dict[str, str] | None = None,
    with_sys_task: bool = False,
    two_tech_groups: bool = False,
):
    session, _ = ensure_session(PROJECT, SPEC, None)
    session.tech_profile.engine_plugin_id = engine
    session.tech_profile.engine_selection_source = "explicit_request"
    ensure_task(session, "TECH-001")
    groups = {
        "TG-BOOT": {
            "group_id": "TG-BOOT",
            "required": True,
            "task_ids": ["TECH-001"],
            "depends_on": [],
        }
    }
    if two_tech_groups:
        ensure_task(session, "TECH-002")
        groups["TG-CORE"] = {
            "group_id": "TG-CORE",
            "required": True,
            "task_ids": ["TECH-002"],
            "depends_on": ["TG-BOOT"],
        }
    if with_sys_task:
        session.tasks["SYS-001"] = TaskRecord(
            task_id="SYS-001",
            title="主系统",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            req_id="SYS-001",
            gdd_ref="GDD-M01",
            writable_paths=["game/src/"],
        )
        groups["TG-M01"] = {
            "group_id": "TG-M01",
            "required": True,
            "task_ids": ["SYS-001"],
            "depends_on": ["TG-BOOT"],
        }
    bundle, _ = ensure_bundle(PROJECT, SPEC, None, session)
    approval = None
    if include_approval:
        files: dict[str, dict[str, str]] = {}
        for rel, content in (scenario_files or {}).items():
            files[rel] = {
                "content": content,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            }
        approval = {
            "version": 1,
            "approved_by": "fixture-human-director",
            "files": files,
            "manifest_sha256": stable_json_sha256(files),
        }
    published = publish_plan(
        session,
        {
            "revision_seq": 1,
            "groups": groups,
            "task_edges": {tid: list(task.depends_on) for tid, task in session.tasks.items()},
        },
        bundle=bundle,
        scenario_approval=approval,
        check_config={"config_sha256": "b" * 64, "registry_version": "fixture", "checks": []},
    )
    wrapper = {
        "published_plan": published,
        "graph_sha256": published["plan_sha256"],
        "groups": copy.deepcopy(groups),
    }
    return published, wrapper


def _write_state_events(merger: TotalMerger, states: list[dict[str, str]]) -> None:
    path = merger.repo_path(PROJECT, SPEC) / "contracts" / "state_events.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": "state_events/v1", "states": states}, ensure_ascii=False),
        encoding="utf-8",
    )


class AutoDeriveReleaseContractTests(unittest.TestCase):
    def test_html_auto_derives_from_approved_plan_without_explicit_config(self):
        published, plan = _make_approved_plan(engine="html5-web", include_approval=True)
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda *_: plan,
                require_published_plan=True,
            )
            contract = merger._release_contract(PROJECT, SPEC)
        self.assertIsNotNone(contract)
        self.assertEqual(contract.engine, "html5-web")
        self.assertEqual(contract.approval_id, f"auto-g2-{published['plan_sha256'][:12]}")
        self.assertEqual(contract.contract_source, "auto_derived_from_approved_plan")
        self.assertEqual(
            [case.model_dump(mode="json") for case in contract.html_cases],
            default_html_cases(),
        )
        self.assertEqual(contract.scenario_sha256, stable_json_sha256({}))
        self.assertEqual(contract.plan_sha256, published["plan_sha256"])

    def test_godot_auto_derives_custom_state_names_and_scenario_trigger(self):
        rel = f"{get_scenario_dir('SYS-001')}index.yaml"
        scenario = _scenario_file()
        published, plan = _make_approved_plan(
            engine="godot4-2d",
            include_approval=True,
            scenario_files={rel: scenario},
            with_sys_task=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda *_: plan,
                require_published_plan=True,
            )
            _write_state_events(merger, [{
                "id": "ST_GAME_PHASE",
                "value_type": "enum(IDLE|RUNNING|VICTORY|DEFEAT)",
            }])
            contract = merger._release_contract(PROJECT, SPEC)
        self.assertIsNotNone(contract)
        self.assertEqual(contract.engine, "godot4-2d")
        self.assertEqual(contract.contract_source, "auto_derived_from_approved_plan")
        steps = contract.godot_cases[0].steps
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertEqual(step.before, "idle")
        self.assertEqual(step.after, "victory")
        self.assertEqual(step.outcome, "win")
        self.assertEqual(step.action, "IN_GO:press")
        self.assertNotIn(step.before, {"playing", "won"})
        self.assertNotIn(step.after, {"playing", "won"})
        self.assertEqual(
            contract.scenario_files,
            {rel: hashlib.sha256(scenario.encode("utf-8")).hexdigest()},
        )

    def test_godot_custom_state_without_pure_scenario_uses_finish_alias(self):
        _, plan = _make_approved_plan(
            engine="godot4-2d", include_approval=True, scenario_files=None, with_sys_task=False
        )
        state_events = {
            "states": [{"id": "ST_GAME_PHASE", "value_type": "enum(MENU|RUNNING|DEFEAT)"}]
        }
        cases = derive_godot_entry_cases(
            plan["published_plan"], {}, state_events=state_events
        )
        self.assertIsNotNone(cases)
        step = cases[0]["steps"][0]
        self.assertEqual((step["before"], step["after"], step["outcome"]),
                         ("menu", "defeat", "loss"))
        self.assertEqual(step["action"], "finish")

    def test_godot_without_terminal_state_fails_closed(self):
        _, plan = _make_approved_plan(
            engine="godot4-2d", include_approval=True, scenario_files=None, with_sys_task=False
        )
        state_events = {
            "states": [{"id": "ST_GAME_PHASE", "value_type": "enum(MENU|RUNNING)"}]
        }
        self.assertIsNone(
            derive_godot_entry_cases(plan["published_plan"], {}, state_events=state_events)
        )
        plan["state_events"] = state_events
        self.assertIsNone(derive_auto_release_contract(PROJECT, SPEC, plan))

    def test_no_g2_approved_scenarios_never_auto_derives(self):
        published, plan = _make_approved_plan(engine="html5-web", include_approval=False)
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda *_: plan,
                require_published_plan=True,
            )
            self.assertIsNone(merger._release_contract(PROJECT, SPEC, required=False))
            with self.assertRaises(IntegrationError) as caught:
                merger._release_contract(PROJECT, SPEC, required=True)
        self.assertEqual(caught.exception.evidence["reason"],
                         "release_contract_missing_or_ambiguous")
        self.assertIsNone(derive_auto_release_contract(PROJECT, SPEC, plan))
        self.assertIsNotNone(published)  # plan exists; only G2 approval is missing

    def test_explicit_contract_is_highest_priority_and_fails_closed(self):
        published, plan = _make_approved_plan(engine="html5-web", include_approval=True)
        explicit = {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "approval_id": "operator-explicit",
            "plan_sha256": published["plan_sha256"],
            "scenario_files": {},
            "scenario_sha256": stable_json_sha256({}),
            "required_groups": sorted(plan["groups"]),
            "optional_groups": [],
            "engine": "html5-web",
            "html_cases": default_html_cases(),
        }
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(
                tmp,
                release_contracts=[explicit],
                release_plan_provider=lambda *_: plan,
                require_published_plan=True,
            )
            contract = merger._release_contract(PROJECT, SPEC)
            self.assertEqual(contract.approval_id, "operator-explicit")
            self.assertIsNone(contract.contract_source)

            tampered_plan_sha = copy.deepcopy(explicit)
            tampered_plan_sha["plan_sha256"] = "0" * 64
            merger.release_contracts = [tampered_plan_sha]
            with self.assertRaises(IntegrationError) as caught:
                merger._release_contract(PROJECT, SPEC)
            self.assertEqual(caught.exception.evidence["reason"], "release_plan_changed")

            tampered_groups = copy.deepcopy(explicit)
            tampered_groups["required_groups"] = ["TG-BOOT", "TG-EXTRA"]
            merger.release_contracts = [tampered_groups]
            with self.assertRaises(IntegrationError) as caught:
                merger._release_contract(PROJECT, SPEC)
            self.assertEqual(caught.exception.evidence["reason"], "release_plan_changed")

            malformed = copy.deepcopy(explicit)
            malformed.pop("approval_id")
            merger.release_contracts = [malformed]
            with self.assertRaises(IntegrationError) as caught:
                merger._release_contract(PROJECT, SPEC)
            self.assertEqual(caught.exception.evidence["reason"], "release_contract_invalid")

            merger.release_contracts = [copy.deepcopy(explicit), copy.deepcopy(explicit)]
            with self.assertRaises(IntegrationError) as caught:
                merger._release_contract(PROJECT, SPEC)
            self.assertEqual(caught.exception.evidence["reason"],
                             "release_contract_missing_or_ambiguous")

    def test_expected_groups_auto_initializes_and_preserves_manual_override(self):
        _, plan = _make_approved_plan(engine="html5-web", include_approval=True, two_tech_groups=True)
        expected = sorted(plan["groups"])
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(tmp, release_plan_provider=lambda *_: plan)
            merger._ensure_integration(PROJECT, SPEC)
            row = merger.store.get_integration(PROJECT, SPEC)
            self.assertEqual(row["expected_groups"], expected)
            self.assertEqual(
                merger._snapshot(PROJECT, SPEC).expected_groups, expected
            )

            manual = list(reversed(expected))
            merger.store.update_integration(PROJECT, SPEC, expected_groups=manual)
            merger._ensure_integration(PROJECT, SPEC)
            self.assertEqual(
                merger.store.get_integration(PROJECT, SPEC)["expected_groups"], manual
            )

    def test_completion_blockers_computes_real_missing_and_merged_count(self):
        _, plan = _make_approved_plan(
            engine="godot4-2d",
            include_approval=True,
            scenario_files=None,
            two_tech_groups=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda *_: plan,
                require_published_plan=True,
                qa_config={"model": "fixture-review", "mode": "real"},
            )
            merger._ensure_integration(PROJECT, SPEC)
            expected = sorted(plan["groups"])
            self.assertEqual(
                merger.store.get_integration(PROJECT, SPEC)["expected_groups"], expected
            )
            for gid in expected:
                merger.store.insert_package({
                    "project_id": PROJECT,
                    "spec_version": SPEC,
                    "group_id": gid,
                    "package_sha256": stable_json_sha256({"gid": gid}),
                    "status": "MERGED",
                })
            blockers, missing, merged = merger._completion_blockers(PROJECT, SPEC)
            self.assertIn("RELEASE_CONTRACT_REQUIRED", blockers)
            self.assertEqual(missing, [], "8/8 merged must not be reported as missing")
            self.assertEqual(merged, len(expected))

            merger.store.update_package(
                PROJECT, SPEC, expected[0],
                stable_json_sha256({"gid": expected[0]}),
                status="QUEUED",
            )
            blockers, missing, merged = merger._completion_blockers(PROJECT, SPEC)
            self.assertIn("RELEASE_CONTRACT_REQUIRED", blockers)
            self.assertEqual(missing, [expected[0]])
            self.assertEqual(merged, len(expected) - 1)

    def test_unapproved_basis_blocker_still_reports_real_package_progress(self):
        _, plan = _make_approved_plan(
            engine="html5-web", include_approval=False, two_tech_groups=True
        )
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda *_: plan,
                require_published_plan=True,
                qa_config={"model": "fixture-review", "mode": "real"},
            )
            merger._ensure_integration(PROJECT, SPEC)
            expected = sorted(plan["groups"])
            for gid in expected:
                merger.store.insert_package({
                    "project_id": PROJECT,
                    "spec_version": SPEC,
                    "group_id": gid,
                    "package_sha256": stable_json_sha256({"gid": gid}),
                    "status": "MERGED",
                })
            blockers, missing, merged = merger._completion_blockers(PROJECT, SPEC)
            self.assertIn("APPROVED_ACCEPTANCE_BASIS_REQUIRED", blockers)
            self.assertEqual(missing, [])
            self.assertEqual(merged, len(expected))


class ProjDe635bCloneTests(unittest.TestCase):
    def test_readonly_clone_derives_valid_godot_contract(self):
        db_path = ROOT / ".execution_plane" / "execution.sqlite3"
        state_events_path = (
            ROOT / ".execution_plane" / "total_integration" / "proj-de635b"
            / "v1.0.0" / "repo" / "contracts" / "state_events.json"
        )
        if not db_path.is_file() or not state_events_path.is_file():
            self.skipTest("本机无 proj-de635b 只读快照数据")
        uri = f"file:{db_path.as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        con.execute("PRAGMA query_only=ON")
        try:
            row = con.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                ("proj-de635b", "v1.0.0"),
            ).fetchone()
        finally:
            con.close()
        self.assertIsNotNone(row, "proj-de635b published plan missing")
        real_plan = json.loads(row[0])
        published = real_plan["published_plan"]
        state_events = json.loads(state_events_path.read_text(encoding="utf-8"))
        # Everything below uses only memory + a temp copy; real .execution_plane is read-only.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_contract = (
                root / "total_integration" / "proj-de635b" / "v1.0.0"
                / "repo" / "contracts" / "state_events.json"
            )
            repo_contract.parent.mkdir(parents=True, exist_ok=True)
            repo_contract.write_text(
                json.dumps(state_events, ensure_ascii=False), encoding="utf-8"
            )
            (root / "published_plan.json").write_text(
                json.dumps(published, ensure_ascii=False), encoding="utf-8"
            )
            plan = {
                "published_plan": published,
                "graph_sha256": published["plan_sha256"],
                "groups": copy.deepcopy(published["groups"]),
            }
            contract = derive_auto_release_contract(
                "proj-de635b", "v1.0.0", plan, state_events=state_events
            )
            self.assertIsNotNone(contract)
            self.assertEqual(contract.engine, "godot4-2d")
            self.assertEqual(contract.contract_source, "auto_derived_from_approved_plan")
            self.assertEqual(contract.approval_id,
                             f"auto-g2-{published['plan_sha256'][:12]}")
            self.assertEqual(len(contract.required_groups), 8)
            step = contract.godot_cases[0].steps[0]
            self.assertEqual((step.before, step.after, step.outcome),
                             ("playing", "won", "win"))
            self.assertEqual(step.action, "finish")
            self.assertEqual(len(contract.scenario_files), 3)
            for digest in contract.scenario_files.values():
                self.assertEqual(len(digest), 64)
            merger = TotalMerger(
                root,
                release_plan_provider=lambda *_: plan,
                require_published_plan=True,
            )
            via_merger = merger._release_contract("proj-de635b", "v1.0.0")
            self.assertEqual(via_merger.identity, contract.identity)


class RunAllOperatorOverrideTests(unittest.TestCase):
    def test_optional_total_release_contracts_passthrough(self):
        import run_all

        contract = {"project_id": PROJECT, "spec_version": SPEC}
        base = {"total_release_contracts": [contract]}
        with patch.object(run_all, "_load_base_yaml", return_value=copy.deepcopy(base)):
            _, l3 = run_all.build_runtime_configs(
                ROOT,
                mock=False,
                l2_state=None,
                l2_workspace=None,
                l3_state=None,
                handoff_root=None,
                template_cfg=None,
            )
        self.assertEqual(l3.get("total_release_contracts"), [contract])
        with patch.object(run_all, "_load_base_yaml", return_value={}):
            _, l3_default = run_all.build_runtime_configs(
                ROOT,
                mock=False,
                l2_state=None,
                l2_workspace=None,
                l3_state=None,
                handoff_root=None,
                template_cfg=None,
            )
        self.assertNotIn("total_release_contracts", l3_default)


if __name__ == "__main__":
    unittest.main()

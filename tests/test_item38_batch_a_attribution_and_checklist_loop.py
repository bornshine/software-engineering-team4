"""Item 38 batch A regression tests: attribution consistency + QA-FINAL checklist loop.

1. P0-1B: ``total_merger`` normalizes Godot ``res://`` paths (adding ``game/``)
   and filters ``PASS`` findings so they never consume the findings quota or
   push innocent groups into ``suggested_reject_groups``.
2. P0-1C: ``_total_rework_proposal`` collects ``failing_symbol_or_path`` and
   normalizes it before ``evidence_catalog`` lookup.
3. P0-1D: ``level2_qa._l2_owner_group_for_finding`` uses longest-prefix matching
   and prefers business groups over skeleton/bootstrap groups;
   ``fault_localizer._owners_of_path`` normalizes paths and prefers non-TECH
   tasks on equal-length ties.
4. P0-1A: ``build_group_entry`` only emits ``qa_final_rework_checklists`` when
   non-empty; checklist-bearing packages bypass ``SE_EXEC_LEAN_VERIFY=1``,
   the checklist is injected into the merged ``L2.QA`` context, the review
   prompt puts it in payload plus a hard per-item verification requirement,
   and ``is_tier1_lean`` never skips checklist items.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from execution_plane._service_produce import _is_tier1_lean_item
from execution_plane._service_total import (
    _normalize_total_rework_ref,
    build_qa_final_rework_checklist,
)
from execution_plane.service import ExecutionService
from execution_plane.total_adapter import build_group_entry
from execution_plane.total_merger import (
    TotalMerger,
    _projection_norm_rel,
)
from execution_plane.total_verify import (
    _lean_verify_allowed,
    run_l2_group_reviews,
)
from orchestrator import fault_localizer
from se_contracts.hashing import stable_json_sha256
from se_contracts.level2_qa import (
    _l2_owner_group_for_finding,
    build_l2_review_messages,
)
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    TaskKind,
    TaskRecord,
)

RAW_GODOT_PATH = "res://scripts/audio_bus.gd::play_sfx:42"
NORMALIZED_GODOT_PATH = "game/scripts/audio_bus.gd"


def _write_files(root: Path, rels) -> None:
    for rel, text in dict(rels).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _l1_json() -> dict:
    return Level1Report(
        passed=True, failed_checks=[], manual_required=[], details={}
    ).model_dump(mode="json")


def _plan_groups():
    return {
        "TG-BOOTSTRAP-TECH": {
            "group_id": "TG-BOOTSTRAP-TECH",
            "group_kind": "bootstrap",
            "task_ids": ["TECH-001"],
            "item_policies": {
                "TECH-001": {"task_id": "TECH-001", "write_scope": ["game/"]}
            },
        },
        "TG-AUDIO": {
            "group_id": "TG-AUDIO",
            "group_kind": "production",
            "task_ids": ["SYS-001"],
            "item_policies": {
                "SYS-001": {
                    "task_id": "SYS-001",
                    "write_scope": ["game/scripts/"],
                }
            },
        },
        "TG-ART": {
            "group_id": "TG-ART",
            "group_kind": "production",
            "task_ids": ["ART-001"],
            "item_policies": {
                "ART-001": {
                    "task_id": "ART-001",
                    "write_scope": ["game/art/"],
                }
            },
        },
    }


def _qa_report(findings):
    return {
        "schema_version": "qa_final_report/v2",
        "project_id": "proj-item38",
        "spec_version": "v1.0.0",
        "passed": False,
        "release_eligible": False,
        "blocking_reasons": ["l2_qa_failed"],
        "release_blockers": [],
        "verification_mode": "real",
        "rework_generation": 5,
        "l2_report": {
            "decision": "FAIL",
            "reviewer_model": "reviewer-item38",
            "summary": "QA-FINAL 终检未通过",
            "notes": ["终检发现缺陷"],
            "findings": findings,
        },
    }


class PathNormalizationTest(unittest.TestCase):
    def test_res_godot_path_normalizes_in_all_three_layers(self) -> None:
        self.assertEqual(
            _projection_norm_rel(RAW_GODOT_PATH), NORMALIZED_GODOT_PATH
        )
        self.assertEqual(
            _projection_norm_rel("res://game/src/main.gd"),
            "game/src/main.gd",
        )
        self.assertEqual(
            _normalize_total_rework_ref(RAW_GODOT_PATH),
            NORMALIZED_GODOT_PATH,
        )

        task_audio = TaskRecord(
            task_id="SYS-001",
            kind=TaskKind.SYS,
            role="system",
            title="audio",
            priority="P0",
            dev_stage="DEV_STAGE_2",
            writable_paths=["game/scripts/"],
        )
        session = NS(tasks={"SYS-001": task_audio})
        self.assertEqual(
            fault_localizer._owners_of_path(RAW_GODOT_PATH, session),
            ["SYS-001"],
        )

        # total_merger projection: raw res:// path resolves to the real
        # game/scripts/ owner via normalized path prefix scoring.
        with tempfile.TemporaryDirectory(prefix="item38-proj-") as tmp:
            plan = {"published_plan": {"groups": _plan_groups()}}
            merger = TotalMerger(
                tmp, release_plan_provider=lambda pid, spec: plan
            )
            qa = merger._project_qa_summary({
                "project_id": "proj-item38",
                "spec_version": "v1.0.0",
                "qa_final_report": _qa_report([
                    {
                        "ac_id": "QA-FINAL-AC1",
                        "result": "FAIL",
                        "failure_category": "OTHER",
                        "failing_symbol_or_path": RAW_GODOT_PATH,
                        "evidence": "音效触发错误",
                        "fix_hint": "修复音效总线",
                    }
                ]),
                "rework_generation": 5,
                "expected_groups": ["TG-BOOTSTRAP-TECH", "TG-AUDIO"],
            })
        self.assertIsNotNone(qa)
        finding = (qa.get("l2_findings") or [])[0]
        self.assertEqual(finding["path"], NORMALIZED_GODOT_PATH)
        self.assertEqual(finding["group_id"], "TG-AUDIO")

    def test_total_rework_proposal_collects_and_normalizes_failing_path(self) -> None:
        service = object.__new__(ExecutionService)
        group = {
            "group_id": "TG-AUDIO",
            "state_revision": 3,
            "candidate": {
                "candidate_id": "cand-item38",
                "package_sha256": "a" * 64,
                "items": {
                    "SYS-001": {
                        "task_id": "SYS-001",
                        "source_task_id": "SYS-001",
                        "derived": False,
                        "files": [NORMALIZED_GODOT_PATH],
                    },
                    "ART-001": {
                        "task_id": "ART-001",
                        "source_task_id": "ART-001",
                        "derived": False,
                        "files": ["game/art/hero.svg"],
                    },
                },
            },
            "delivery": {"managed_outputs": [], "verification": []},
        }
        failure = {
            "code": "E8_L2_QA_FAILED",
            "detail": "总合流 L2.QA 未通过",
            "evidence": {
                "findings": [
                    {
                        "ac_id": "AC-1",
                        "result": "FAIL",
                        "failing_symbol_or_path": RAW_GODOT_PATH,
                        "evidence": "音效播放失败",
                    }
                ]
            },
        }
        proposal = service._total_rework_proposal(group, {"verification": []}, failure)
        self.assertEqual(proposal["scope"], "item")
        self.assertEqual(proposal["target_task_id"], "SYS-001")
        self.assertAlmostEqual(proposal["confidence"], 0.95)

    def test_projection_filters_pass_findings_and_suggested_groups(self) -> None:
        findings = [
            {
                "ac_id": "AC-PASS",
                "result": "PASS",
                "failure_category": "OTHER",
                "failing_symbol_or_path": "game/art/hero.svg",
                "evidence": "美术通过",
                "suspect_upstream_task_id": "ART-001",
            },
            {
                "ac_id": "AC-OK",
                "result": "OK",
                "failure_category": "OTHER",
                "path": "game/art/hero.svg",
                "evidence": "通过",
            },
            {
                "ac_id": "AC-FAIL",
                "result": "FAIL",
                "failure_category": "OTHER",
                "failing_symbol_or_path": RAW_GODOT_PATH,
                "evidence": "音效播放失败",
                "fix_hint": "修复音效总线",
            },
        ]
        with tempfile.TemporaryDirectory(prefix="item38-pass-") as tmp:
            plan = {"published_plan": {"groups": _plan_groups()}}
            merger = TotalMerger(
                tmp, release_plan_provider=lambda pid, spec: plan
            )
            qa = merger._project_qa_summary({
                "project_id": "proj-item38",
                "spec_version": "v1.0.0",
                "qa_final_report": _qa_report(findings),
                "rework_generation": 5,
                "expected_groups": [
                    "TG-BOOTSTRAP-TECH", "TG-AUDIO", "TG-ART",
                ],
            })
        self.assertIsNotNone(qa)
        kept = qa.get("l2_findings") or []
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["ac_id"], "AC-FAIL")
        self.assertEqual(kept[0]["path"], NORMALIZED_GODOT_PATH)
        self.assertEqual(kept[0]["group_id"], "TG-AUDIO")
        self.assertEqual(qa.get("suggested_reject_groups"), ["TG-AUDIO"])
        self.assertNotIn("TG-ART", qa.get("suggested_reject_groups") or [])


class OwnerGroupAttributionTest(unittest.TestCase):
    def test_owner_group_prefers_business_over_skeleton_and_longest_prefix(self) -> None:
        base_plan = {"groups": _plan_groups()}
        owner = _l2_owner_group_for_finding(
            NORMALIZED_GODOT_PATH,
            None,
            current_group_id=None,
            published_plan=base_plan,
        )
        self.assertEqual(owner, "TG-AUDIO")

        # Even when both groups declare the exact same broad scope, the
        # non-skeleton business group wins over the bootstrap skeleton group.
        same_scope_plan = {
            "groups": {
                "TG-BOOTSTRAP-TECH": {
                    "group_id": "TG-BOOTSTRAP-TECH",
                    "group_kind": "bootstrap",
                    "task_ids": ["TECH-001"],
                    "item_policies": {
                        "TECH-001": {
                            "task_id": "TECH-001",
                            "write_scope": ["game/"],
                        }
                    },
                },
                "TG-GAME": {
                    "group_id": "TG-GAME",
                    "group_kind": "production",
                    "task_ids": ["SYS-001"],
                    "item_policies": {
                        "SYS-001": {
                            "task_id": "SYS-001",
                            "write_scope": ["game/"],
                        }
                    },
                },
            }
        }
        self.assertEqual(
            _l2_owner_group_for_finding(
                "game/src/main.gd",
                None,
                current_group_id=None,
                published_plan=same_scope_plan,
            ),
            "TG-GAME",
        )

        # Longer directory prefix wins among business groups.
        nested_plan = {
            "groups": {
                "TG-BOOTSTRAP-TECH": base_plan["groups"]["TG-BOOTSTRAP-TECH"],
                "TG-SRC": {
                    "group_id": "TG-SRC",
                    "group_kind": "production",
                    "task_ids": ["SYS-010"],
                    "item_policies": {
                        "SYS-010": {
                            "task_id": "SYS-010",
                            "write_scope": ["game/src/"],
                        }
                    },
                },
                "TG-SYS": {
                    "group_id": "TG-SYS",
                    "group_kind": "production",
                    "task_ids": ["SYS-020"],
                    "item_policies": {
                        "SYS-020": {
                            "task_id": "SYS-020",
                            "write_scope": ["game/src/systems/"],
                        }
                    },
                },
            }
        }
        self.assertEqual(
            _l2_owner_group_for_finding(
                "game/src/systems/sys_020_system.json",
                None,
                current_group_id=None,
                published_plan=nested_plan,
            ),
            "TG-SYS",
        )

        # Exact file scope outranks a directory prefix.
        exact_plan = {
            "groups": {
                "TG-DIR": {
                    "group_id": "TG-DIR",
                    "group_kind": "production",
                    "task_ids": ["SYS-010"],
                    "item_policies": {
                        "SYS-010": {
                            "task_id": "SYS-010",
                            "write_scope": ["game/src/"],
                        }
                    },
                },
                "TG-EXACT": {
                    "group_id": "TG-EXACT",
                    "group_kind": "production",
                    "task_ids": ["INTEG-RUNTIME"],
                    "item_policies": {
                        "INTEG-RUNTIME": {
                            "task_id": "INTEG-RUNTIME",
                            "write_scope": ["game/src/main.gd"],
                        }
                    },
                },
            }
        }
        self.assertEqual(
            _l2_owner_group_for_finding(
                "game/src/main.gd",
                None,
                current_group_id=None,
                published_plan=exact_plan,
            ),
            "TG-EXACT",
        )

        # Skeleton group still owns paths no business group covers.
        self.assertEqual(
            _l2_owner_group_for_finding(
                "game/tools/run_unit_tests.gd",
                None,
                current_group_id=None,
                published_plan=base_plan,
            ),
            "TG-BOOTSTRAP-TECH",
        )

    def test_fault_localizer_owners_normalize_and_prefer_non_tech_on_tie(self) -> None:
        tasks = {
            "TECH-001": TaskRecord(
                task_id="TECH-001",
                kind=TaskKind.TECH,
                role="tech",
                title="tech",
                priority="P0",
                dev_stage="DEV_STAGE_1",
                writable_paths=["game/src/main.gd"],
            ),
            "INTEG-RUNTIME": TaskRecord(
                task_id="INTEG-RUNTIME",
                kind=TaskKind.INTEG,
                role="integ",
                title="integ",
                priority="P0",
                dev_stage="DEV_STAGE_3",
                writable_paths=["game/src/main.gd"],
            ),
            "SYS-001": TaskRecord(
                task_id="SYS-001",
                kind=TaskKind.SYS,
                role="system",
                title="audio",
                priority="P0",
                dev_stage="DEV_STAGE_2",
                writable_paths=["game/scripts/"],
            ),
        }
        session = NS(tasks=tasks)

        self.assertEqual(
            fault_localizer._owners_of_path(RAW_GODOT_PATH, session),
            ["SYS-001"],
        )
        # Equal-length tie: non-TECH task preferred over TECH skeleton task.
        self.assertEqual(
            fault_localizer._owners_of_path("res://src/main.gd::_ready:12", session),
            ["INTEG-RUNTIME"],
        )


def _checklist():
    return build_qa_final_rework_checklist(
        "TG-AUDIO",
        5,
        "终检缺陷必须同时修复",
        [
            {
                "group_id": "TG-AUDIO",
                "ac_id": "QA-FINAL-AC1",
                "category": "AUDIO",
                "path": NORMALIZED_GODOT_PATH,
                "detail": "音效播放未触发",
                "suggested_fix": "接入音频模块",
            },
            {
                "group_id": "TG-AUDIO",
                "ac_id": "QA-FINAL-AC2",
                "category": "OTHER",
                "path": "game/scripts/audio_bus.gd",
                "detail": "音量闪避缺失",
                "suggested_fix": "实现闪避曲线",
            },
        ],
    )


class ChecklistLoopTest(unittest.TestCase):
    def _build_group(self, checklists=None):
        items = {
            "SYS-001": {
                "task_id": "SYS-001",
                "source_task_id": "SYS-001",
                "versions": [],
            }
        }
        if checklists is not None:
            items["SYS-001"]["qa_final_rework_checklist"] = checklists
        group = {
            "group_id": "TG-AUDIO",
            "manifest": {
                "groups": [{
                    "group_kind": "production",
                    "depends_on": [],
                }],
                "authorization_id": "auth-1",
                "revision_seq": 1,
                "graph_sha256": "g" * 64,
            },
            "items": items,
        }
        plan = {
            "groups": {
                "TG-AUDIO": {
                    "group_id": "TG-AUDIO",
                    "group_kind": "production",
                    "task_ids": ["SYS-001"],
                    "depends_on": [],
                    "item_policies": {
                        "SYS-001": {
                            "task_id": "SYS-001",
                            "write_scope": ["game/scripts/"],
                        }
                    },
                }
            }
        }
        return plan, group

    def test_build_group_entry_only_emits_non_empty_checklists(self) -> None:
        plan, group = self._build_group()
        plain = build_group_entry(plan, group)
        self.assertNotIn("qa_final_rework_checklists", plain)
        self.assertEqual(
            stable_json_sha256(plain),
            stable_json_sha256(build_group_entry(plan, group)),
        )

        plan2, group2 = self._build_group({})
        self.assertNotIn("qa_final_rework_checklists", build_group_entry(plan2, group2))

        checklist = _checklist()
        plan3, group3 = self._build_group(checklist)
        entry = build_group_entry(plan3, group3)
        self.assertEqual(
            entry.get("qa_final_rework_checklists"),
            {"SYS-001": checklist},
        )
        # Entry holds a defensive copy; mutating the source item is isolated.
        group3["items"]["SYS-001"]["qa_final_rework_checklist"]["reason"] = "mutated"
        self.assertEqual(
            entry["qa_final_rework_checklists"]["SYS-001"]["reason"],
            "终检缺陷必须同时修复",
        )

    def test_checklist_bypasses_lean_verify_and_injects_into_l2_review(self) -> None:
        checklist = _checklist()
        group_entry = {
            "group_id": "TG-AUDIO",
            "group_kind": "production",
            "task_ids": ["SYS-001"],
            "item_policies": {
                "SYS-001": {
                    "task_id": "SYS-001",
                    "write_scope": ["game/scripts/"],
                }
            },
            "qa_final_rework_checklists": {"SYS-001": checklist},
        }
        with patch.dict(os.environ, {"SE_EXEC_LEAN_VERIFY": "1"}):
            self.assertFalse(
                _lean_verify_allowed(
                    group_entry, has_integ_task=False, is_mock=False
                )
            )
            self.assertTrue(
                _lean_verify_allowed(
                    {"group_id": "TG-OTHER", "task_ids": ["ART-001"]},
                    has_integ_task=False,
                    is_mock=False,
                )
            )

        task = TaskRecord(
            task_id="ART-001",
            title="美术",
            kind=TaskKind.ART,
            role="artist",
            priority="P0",
            dev_stage="DEV_STAGE_2",
            writable_paths=["game/art/"],
        )
        task2 = TaskRecord(
            task_id="ART-002",
            title="美术二",
            kind=TaskKind.ART,
            role="artist",
            priority="P0",
            dev_stage="DEV_STAGE_2",
            writable_paths=["game/art2/"],
        )
        session = NS(
            tasks={"ART-001": task, "ART-002": task2},
            demo_faults={},
            tech_profile=NS(engine_plugin_id="godot4-2d"),
        )
        review_group = {
            "group_id": "TG-ART",
            "group_kind": "production",
            "task_ids": ["ART-001", "ART-002"],
            "item_policies": {
                "ART-001": {"task_id": "ART-001", "write_scope": ["game/art/"]},
                "ART-002": {"task_id": "ART-002", "write_scope": ["game/art2/"]},
            },
            "qa_final_rework_checklists": {"ART-001": checklist},
        }
        artifacts = {
            "ART-001": {"files": [{"path": "game/art/hero.svg"}]},
            "ART-002": {"files": [{"path": "game/art2/hero.svg"}]},
        }
        captured = {}
        report = Level2Report(
            decision="PASS", reviewer_model="qa-item38", findings=[]
        )

        def fake_qa(t, ctx, *_args, **_kwargs):
            captured[t.task_id] = copy.deepcopy(ctx)
            return report

        with tempfile.TemporaryDirectory(prefix="item38-l2-") as tmp:
            workdir = Path(tmp)
            _write_files(workdir, {
                "game/art/hero.svg": "<svg></svg>\n",
                "game/art2/hero.svg": "<svg></svg>\n",
            })
            with patch(
                "execution_plane.total_verify.run_level2_qa",
                side_effect=fake_qa,
            ):
                result = run_l2_group_reviews(
                    session,
                    None,
                    review_group,
                    artifacts,
                    workdir,
                    {"ART-001": _l1_json(), "ART-002": _l1_json()},
                    is_mock_mode=False,
                    qa_config={},
                )
        self.assertEqual(result["errors"], {})
        self.assertEqual(result["failures"], [])
        self.assertEqual(captured["ART-001"]["qa_final_rework_checklist"], checklist["text"])
        self.assertNotIn("qa_final_rework_checklist", captured["ART-002"])

    def test_l2_review_messages_inject_checklist_payload_and_hard_rule(self) -> None:
        task = TaskRecord(
            task_id="INTEG-RUNTIME",
            title="运行时联调",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/main.js", "game/index.html"],
        )
        checklist = _checklist()
        checklist_text = checklist["text"]
        ctx = {
            "acceptance_criteria": [
                {"ac_id": "INTEG-RUNTIME-AC4", "text": "无骨架残留。"},
            ],
            "requirement": {"task_id": "INTEG-RUNTIME", "title": "运行时联调"},
            "output_contract": {
                "engine_plugin_id": "html5-web",
                "required_files": ["game/src/main.js", "game/index.html"],
            },
            "qa_final_rework_checklist": checklist_text,
        }
        with tempfile.TemporaryDirectory(prefix="item38-prompt-") as tmp:
            workdir = Path(tmp)
            _write_files(workdir, {
                "game/src/main.js": "export const ok = true;\n",
                "game/index.html": '<script type="module" src="./src/main.js"></script>\n',
            })
            messages = build_l2_review_messages(
                task,
                ctx,
                Level1Report(passed=True),
                workdir,
                ["game/src/main.js", "game/index.html"],
                candidate_files=["game/src/main.js", "game/index.html"],
            )
            payload = json.loads(messages[1]["content"])
            self.assertEqual(payload.get("qa_final_rework_checklist"), checklist_text)
            prompt = messages[0]["content"]
            for needle in (
                "qa_final_rework_checklist",
                "QA-FINAL 打回返工整改清单",
                "逐条核验",
                "彻底修复",
                "decision='FAIL'",
                "未修复的清单项",
            ):
                self.assertIn(needle, prompt, needle)

            # Without a checklist neither payload key nor hard rule is added.
            plain_ctx = {k: v for k, v in ctx.items() if k != "qa_final_rework_checklist"}
            plain_messages = build_l2_review_messages(
                task,
                plain_ctx,
                Level1Report(passed=True),
                workdir,
                ["game/src/main.js", "game/index.html"],
                candidate_files=["game/src/main.js", "game/index.html"],
            )
            plain_payload = json.loads(plain_messages[1]["content"])
            self.assertNotIn("qa_final_rework_checklist", plain_payload)
            self.assertNotIn(
                "QA-FINAL 打回返工整改清单", plain_messages[0]["content"]
            )

    def test_is_tier1_lean_returns_false_when_checklist_present(self) -> None:
        task = TaskRecord(
            task_id="ART-001",
            title="美术",
            kind=TaskKind.ART,
            role="artist",
            priority="P0",
            dev_stage="DEV_STAGE_2",
            writable_paths=["game/art/"],
        )
        item = {"derived": False}
        with patch.dict(os.environ, {"SE_EXEC_LEAN_VERIFY": "1"}):
            self.assertTrue(
                _is_tier1_lean_item(
                    item, task, is_integ_runtime=False, is_bootstrap_tech=False
                )
            )
            checklist_item = {**item, "qa_final_rework_checklist": _checklist()}
            self.assertFalse(
                _is_tier1_lean_item(
                    checklist_item,
                    task,
                    is_integ_runtime=False,
                    is_bootstrap_tech=False,
                )
            )
            sys_task = task.model_copy(update={"kind": TaskKind.SYS})
            self.assertFalse(
                _is_tier1_lean_item(
                    item, sys_task, is_integ_runtime=False, is_bootstrap_tech=False
                )
            )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_EXEC_LEAN_VERIFY", None)
            self.assertFalse(
                _is_tier1_lean_item(
                    item, task, is_integ_runtime=False, is_bootstrap_tech=False
                )
            )


if __name__ == "__main__":
    unittest.main()

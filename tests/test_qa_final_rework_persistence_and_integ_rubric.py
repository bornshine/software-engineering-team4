"""Regression tests for Item 30 track B:

1. ``reject_total`` persists a bounded ``item["qa_final_rework_checklist"]``
   (generation + reason + per-group L2 findings) that survives single-group
   rejection feedback overwrites and is injected into production feedback.
2. L2 re-authorization via ``_service_remote`` keeps the checklist on items.
3. Checklist injection deduplicates when ``item["feedback"]`` already has it.
4. A newer ``reject_total`` generation replaces the old checklist.
5. Generic 2D INTEG-RUNTIME quality rubric is present in HTML/Godot prompts,
   review checklists and the shared L2 contract, with no project-specific nouns.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from uuid import uuid4

from execution_plane import StandaloneExecutionRuntime
from execution_plane.integ_runtime import (
    ACCEPTANCE_CRITERIA,
    PRODUCE_RULES,
    REVIEW_NOTE,
    acceptance_criteria_for,
    guidance_note_for,
    integ_params,
    produce_rules_for,
    review_note_for,
)
from execution_plane.service import ExecutionService
from execution_plane._service_produce import (
    QA_FINAL_REWORK_CHECKLIST_TITLE,
    _compose_previous_feedback,
)
from execution_plane._service_review import _overwrite_item_feedback
from execution_plane._service_total import (
    QA_FINAL_REWORK_CHECKLIST_LIMIT,
    build_qa_final_rework_checklist,
)
from se_contracts import integ_runtime_contract as l2_contract
from se_contracts.hashing import stable_json_sha256

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"


def _plan_for_reject():
    return {
        "rework_generation": 2,
        "groups": {
            "TG-A": {"group_id": "TG-A", "task_ids": ["SYS-001"]},
            "TG-B": {"group_id": "TG-B", "task_ids": ["AUD-001"]},
        },
        "dispatched": {
            "TG-A": {
                "group_id": "TG-A",
                "delivery": None,
                "items": {
                    "SYS-001": {
                        "task_id": "SYS-001",
                        "source_task_id": "SYS-001",
                        "state": "QUEUED",
                        "feedback": ["旧反馈"],
                    },
                    "SYS-LND-SYS-001": {
                        "task_id": "SYS-LND-SYS-001",
                        "source_task_id": "SYS-001",
                        "derived": True,
                        "state": "QUEUED",
                        "feedback": ["旧反馈"],
                    },
                },
            },
            "TG-B": {
                "group_id": "TG-B",
                "delivery": None,
                "items": {
                    "AUD-001": {
                        "task_id": "AUD-001",
                        "source_task_id": "AUD-001",
                        "state": "QUEUED",
                        "feedback": ["旧反馈"],
                    },
                },
            },
        },
    }


def _reject_result(generation, reason):
    return {
        "action": "reject_total",
        "status": "REWORK",
        "integration": {
            "rework_generation": generation,
            "qa_final": {
                "l2_findings": [
                    {
                        "group_id": "TG-A",
                        "ac_id": f"AC-A-{generation}",
                        "category": "VISUAL_LAYER",
                        "path": "game/src/main.js",
                        "detail": f"TG-A 第 {generation} 代终检图层缺陷",
                        "suggested_fix": "拆分独立图层并退出清层",
                        "suspect_upstream_task_id": "SYS-001",
                    },
                    {
                        "group_id": "TG-B",
                        "ac_id": f"AC-B-{generation}",
                        "category": "AUDIO_WIRING",
                        "path": "game/src/audio.js",
                        "detail": f"TG-B 第 {generation} 代终检音频未接入",
                        "suggested_fix": "主入口真实接入音频模块",
                        "suspect_upstream_task_id": "AUD-001",
                    },
                ],
            },
        },
        "rework": {
            "rework_id": f"rw-{generation}",
            "rework_generation": generation,
            "affected_groups": ["TG-A", "TG-B"],
            "task_ids": ["SYS-001", "AUD-001"],
        },
    }


def _apply_reject(plan, generation, reason):
    service = object.__new__(ExecutionService)
    service._emit = lambda *args, **kwargs: None
    service.remote = None
    captured = {
        "reason": reason,
        "rejected_by": "human_director",
        "audit_id": f"audit-{generation}",
        "rejected_tasks": {"SYS-001", "AUD-001"},
    }
    service._apply_total_project_result(
        None,
        (PROJECT, SPEC),
        plan,
        "reject_total",
        captured,
        _reject_result(generation, reason),
        set(),
    )
    return plan


class QaFinalReworkChecklistPersistenceTest(unittest.TestCase):
    def test_01_reject_total_checklist_survives_single_group_feedback_overwrite(self) -> None:
        plan = _apply_reject(
            _plan_for_reject(), 3, "终检 4 条缺陷必须整改后重验"
        )
        group_a = plan["dispatched"]["TG-A"]
        item = group_a["items"]["SYS-001"]
        derived = group_a["items"]["SYS-LND-SYS-001"]
        checklist = item["qa_final_rework_checklist"]
        self.assertIsInstance(checklist, dict)
        self.assertEqual(checklist["rework_generation"], 3)
        self.assertEqual(checklist["reason"], "终检 4 条缺陷必须整改后重验")
        self.assertEqual(checklist["group_id"], "TG-A")
        self.assertTrue(checklist["l2_findings"])
        for finding in checklist["l2_findings"]:
            self.assertEqual(finding["ac_id"], "AC-A-3")
            self.assertIn("TG-A", finding["detail"])
        self.assertEqual(derived["qa_final_rework_checklist"], checklist)
        self.assertLessEqual(
            len(json.dumps(checklist, ensure_ascii=False)),
            QA_FINAL_REWORK_CHECKLIST_LIMIT,
        )
        self.assertLessEqual(
            len(checklist["text"]), QA_FINAL_REWORK_CHECKLIST_LIMIT
        )
        # Group B only gets its own group_id-filtered finding.
        group_b_item = plan["dispatched"]["TG-B"]["items"]["AUD-001"]
        b_checklist = group_b_item["qa_final_rework_checklist"]
        self.assertEqual(
            [f["ac_id"] for f in b_checklist["l2_findings"]], ["AC-B-3"]
        )

        # Single-group merge rejection overwrites item["feedback"].
        _overwrite_item_feedback(item, "单组合流退回：入口抛错")
        self.assertEqual(item["feedback"], ["单组合流退回：入口抛错"])
        self.assertIs(item["qa_final_rework_checklist"], checklist)

        prev_fb, _rejection = _compose_previous_feedback(
            item,
            {
                "last_total_rejection": {
                    "failure": {
                        "code": "E8_L2_QA_FAILED",
                        "detail": "单组合流退回：入口抛错",
                        "evidence": {},
                    }
                }
            },
        )
        joined = "\n".join(str(entry) for entry in prev_fb)
        self.assertTrue(str(prev_fb[0]).startswith(QA_FINAL_REWORK_CHECKLIST_TITLE))
        self.assertIn("终检 4 条缺陷必须整改后重验", joined)
        self.assertIn("TG-A 第 3 代终检图层缺陷", joined)
        self.assertIn("单组合流退回：入口抛错", joined)
        self.assertEqual(joined.count(checklist["text"]), 1)

    def test_02_l2_redispatch_preserves_checklist_via_remote_authorization(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item30_remote_") as tmp:
            root = Path(tmp)
            rt = StandaloneExecutionRuntime(
                {
                    "state_root": str(root / "l3_state"),
                    "execution_http_bridge": True,
                    "execution_reconcile_interval_seconds": 0,
                },
                base_dir=ROOT,
                force_mock=True,
            )
            self.addCleanup(rt.close)
            session = rt.load_handoff(
                FIXTURE, engine_plugin_id="html5-web", selection_source="test"
            )
            bundle = rt._bundles[PROJECT]
            key = (PROJECT, SPEC)
            with closing(rt.service._connect()) as db, db:
                draft = rt.service._draft(session, bundle)
                plan = {**draft, "dispatched": {}}
                rt.service._save(db, key, plan)
            revision_seq = plan["revision_seq"]
            attachment = {
                "handoff_dir": str(FIXTURE),
                "engine_plugin_id": "html5-web",
                "engine_selection_source": "test",
                "baseline": "test-baseline",
                "head_commit": "0" * 40,
                "tech_commit": None,
                "external_tasks": {},
                "write_scopes": {"TECH-001": ["game/"]},
                "task_contexts": {"TECH-001": {"task_id": "TECH-001"}},
            }
            auth1 = str(uuid4())
            self._send_remote(rt, session, bundle, auth1, revision_seq, attachment, 1)
            checklist = build_qa_final_rework_checklist(
                BOOT,
                3,
                "终检缺陷必须同时修复",
                [
                    {
                        "group_id": BOOT,
                        "ac_id": "AC-TECH-1",
                        "category": "ENTRY",
                        "path": "game/src/main.js",
                        "detail": "入口未接通",
                        "suggested_fix": "接通真实入口",
                    }
                ],
            )
            with closing(rt.service._connect()) as db, db:
                stored = rt.service._load(db, key)
                tech = stored["dispatched"][BOOT]["items"]["TECH-001"]
                tech["qa_final_rework_checklist"] = checklist
                tech["feedback"] = ["旧单组退回原因"]
                tech["state"] = "REJECTED_BY_GOD"
                rt.service._save(db, key, stored)

            auth2 = str(uuid4())
            self._send_remote(rt, session, bundle, auth2, revision_seq, attachment, 2)
            snap = rt.get_snapshot(PROJECT)["groups"][BOOT]
            self.assertEqual(snap["manifest"]["authorization_id"], auth2)
            fresh = snap["items"]["TECH-001"]
            self.assertEqual(fresh["state"], "QUEUED")
            self.assertEqual(fresh["feedback"], ["旧单组退回原因"])
            self.assertEqual(
                fresh.get("qa_final_rework_checklist"), checklist
            )

    @staticmethod
    def _send_remote(rt, session, bundle, auth, revision_seq, attachment, seq):
        event = {
            "event_id": str(uuid4()),
            "event_type": "group_dispatched",
            "interface_version": "exec-v2",
            "source": "orchestrator",
            "project_id": PROJECT,
            "spec_version": SPEC,
            "emitted_at": "2026-12-30T00:00:00Z",
            "emitted_by": "orchestrator",
            "payload": {
                "group_id": BOOT,
                "group_kind": "bootstrap",
                "authorization_id": auth,
                "revision_seq": revision_seq,
            },
        }
        key = (session.project_id, session.spec_version)
        digest = stable_json_sha256({"seq": seq, "event": event, "attachment": attachment})
        with closing(rt.service._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rt.service._receive_remote(
                    db, key, session, bundle, seq, event, attachment, digest
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return event

    def test_03_checklist_injection_dedupes_existing_feedback_copy(self) -> None:
        checklist = build_qa_final_rework_checklist(
            "TG-A",
            3,
            "终检缺陷必须同时修复",
            [
                {
                    "group_id": "TG-A",
                    "ac_id": "AC-1",
                    "category": "STATE",
                    "path": "game/src/main.js",
                    "detail": "点击未推进状态",
                    "suggested_fix": "接通真实输入",
                }
            ],
        )
        item = {
            "task_id": "SYS-001",
            "source_task_id": "SYS-001",
            "versions": [],
            "feedback": [checklist["text"]],
            "qa_final_rework_checklist": checklist,
        }
        prev_fb, _rejection = _compose_previous_feedback(item, {})
        joined = "\n".join(str(entry) for entry in prev_fb)
        self.assertEqual(joined.count(checklist["text"]), 1)
        self.assertEqual(len(prev_fb), 1)
        # Without the existing copy the checklist is prepended once.
        empty_item = {**item, "feedback": ["单组退回原因"]}
        prev_fb2, _ = _compose_previous_feedback(empty_item, {})
        joined2 = "\n".join(str(entry) for entry in prev_fb2)
        self.assertTrue(str(prev_fb2[0]).startswith(QA_FINAL_REWORK_CHECKLIST_TITLE))
        self.assertEqual(joined2.count(checklist["text"]), 1)
        self.assertIn("单组退回原因", joined2)

    def test_04_new_reject_total_generation_replaces_checklist(self) -> None:
        plan = _apply_reject(_plan_for_reject(), 3, "第 3 代终检打回")
        old = plan["dispatched"]["TG-A"]["items"]["SYS-001"][
            "qa_final_rework_checklist"
        ]
        self.assertEqual(old["rework_generation"], 3)
        plan = _apply_reject(plan, 4, "第 4 代终检打回")
        new = plan["dispatched"]["TG-A"]["items"]["SYS-001"][
            "qa_final_rework_checklist"
        ]
        self.assertEqual(new["rework_generation"], 4)
        self.assertEqual(new["reason"], "第 4 代终检打回")
        self.assertEqual(
            [f["ac_id"] for f in new["l2_findings"]], ["AC-A-4"]
        )
        self.assertNotIn("第 3 代终检打回", new["text"])
        self.assertEqual(plan["dispatched"]["TG-B"]["items"]["AUD-001"][
            "qa_final_rework_checklist"
        ]["rework_generation"], 4)


def _rubric_bundle(sys_ids=("SYS-101",), nar_ids=("NAR-007",)):
    def table(ids):
        return NS(stage_deliverables=[NS(req_id=i) for i in ids])

    return NS(
        system_requirements=table(sys_ids),
        narrative_requirements=table(nar_ids),
        art_requirements=table(()),
        audio_requirements=table(()),
        gdd_index=NS(modules=[NS(gdd_id="GDD-M01")]),
    )


def _rubric_session(engine):
    return NS(
        tech_profile=NS(engine_plugin_id=engine),
        tasks={},
        state_events=NS(
            states=[], events=[NS(id="EVT_START")], inputs=[]
        ),
    )


RUBRIC_KEYWORDS = (
    ("独立视觉图层", "退出态清层"),
    ("待机提示", "设备模式"),
    ("音频模块", "多声道", "stop()"),
    ("帧步进", "解耦", "倒计时"),
    ("数组型 binds", "variant"),
)
FORBIDDEN_PROJECT_NOUNS = (
    "西游",
    "女儿国",
    "xiyou",
    "压力阀",
    "锅炉",
    "ST_PRESSURE",
    "DRINK_RIVER",
    "CONCEAL_DISGUISE",
    "SPRING_SAMPLE",
    "COURT_SUSPICION",
    "WATER_CURSE",
    "DEBATE_EXPOSED",
    "BREAK_CURSE",
    "SYS-001",
    "SYS-002",
    "sys-001",
    "sys-002",
)


class Generic2DIntegRubricTest(unittest.TestCase):
    def test_05_html_and_godot_prompts_and_review_include_five_generic_rules(self) -> None:
        for engine in ("html5-web", "godot4-2d"):
            session = _rubric_session(engine)
            bundle = _rubric_bundle()
            params = integ_params(session, bundle)
            prod = produce_rules_for(params)
            review = review_note_for(params)
            guidance = guidance_note_for(params)
            ac_text = " ".join(
                entry["text"] for entry in acceptance_criteria_for(params)
            )
            combined = "\n".join((prod, review, guidance, ac_text))
            for terms in RUBRIC_KEYWORDS:
                for term in terms:
                    self.assertIn(term, prod, (engine, "produce", term))
                    self.assertIn(term, review, (engine, "review", term))
                    self.assertIn(term, guidance, (engine, "guidance", term))
                    self.assertIn(term, ac_text, (engine, "ac", term))
            for noun in FORBIDDEN_PROJECT_NOUNS:
                self.assertNotIn(noun, combined, (engine, noun))

            l2_params = l2_contract.integ_params(session, bundle)
            self.assertEqual(
                l2_contract.acceptance_criteria_for(l2_params),
                acceptance_criteria_for(params),
            )
            self.assertEqual(
                l2_contract.guidance_note_for(l2_params), guidance
            )
            l2_text = "\n".join(
                (
                    l2_contract.guidance_note_for(l2_params),
                    " ".join(
                        entry["text"]
                        for entry in l2_contract.acceptance_criteria_for(l2_params)
                    ),
                    l2_contract.PRODUCE_RULES,
                    l2_contract.REVIEW_NOTE,
                )
            )
            for terms in RUBRIC_KEYWORDS:
                for term in terms:
                    self.assertIn(term, l2_text, (engine, "l2_contract", term))
            self.assertEqual(
                l2_contract.GENERIC_2D_QUALITY_RULES,
                __import__(
                    "execution_plane.integ_runtime", fromlist=["GENERIC_2D_QUALITY_RULES"]
                ).GENERIC_2D_QUALITY_RULES,
            )
            self.assertEqual(
                l2_contract.GENERIC_2D_QUALITY_REVIEW,
                __import__(
                    "execution_plane.integ_runtime", fromlist=["GENERIC_2D_QUALITY_REVIEW"]
                ).GENERIC_2D_QUALITY_REVIEW,
            )

        # Legacy HTML INTEG prompt/review/AC constants also carry the rubric.
        legacy_blobs = (
            PRODUCE_RULES,
            REVIEW_NOTE,
            " ".join(entry["text"] for entry in ACCEPTANCE_CRITERIA),
        )
        for blob in legacy_blobs:
            for terms in RUBRIC_KEYWORDS:
                for term in terms:
                    self.assertIn(term, blob, ("legacy", term))


if __name__ == "__main__":
    unittest.main()

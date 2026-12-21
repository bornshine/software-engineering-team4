from __future__ import annotations

import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

import yaml

from deliberation.engine import DeliberationEngine
from deliberation.plain_language import UI_SIMPLICITY_HARD_RULE
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import DeliberationStage, Step0FormInput
from deliberation.step2_skeleton import _build_merge_rewrite_prompt, _review_instruction
from deliberation.step3_tree_fill import normalize_acceptance_criteria

REPO_ROOT = Path(__file__).resolve().parents[1]
TAG_RE = re.compile(r"^(?:\[[A-Za-z0-9_.-]+-AC\d+\])?\[(?:HARD|ADVISORY|TARGET(?: range=[^\]]+)?)\] ")


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _prepare_step2_ready(eng: DeliberationEngine, project_id: str) -> Any:
    sess = eng.create_project(
        Step0FormInput(
            project_id=project_id,
            seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
            lead_pillars=["narrative"],
            ideation_mode="diverge",
        )
    )
    ps = sess.pillar_states[0]
    green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
    sess, fusion = eng.step1_check_fusion(project_id, main_card_id=green.card_id, sub_card_ids=[])
    assert fusion.overall == "COMPATIBLE"
    sess = eng.step1_confirm_pillar(project_id)
    for p in list(sess.step2.pile_a_proposals):
        action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
        sess = eng.step2_decide_pile_a(project_id, proposal_id=p.proposal_id, action=action)
    for c in list(sess.step2.pile_b_conflicts):
        sess = eng.step2_resolve_pile_b(
            project_id, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY"
        )
    sess = eng.step2_merge_and_verify(project_id)
    assert sess.stage == DeliberationStage.STEP2_FROZEN
    return sess


class _RecordingAdapter:
    mode = "mock"

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.role = getattr(inner, "role", "recording")
        self.provider = getattr(inner, "provider", "mock")
        self.model = getattr(inner, "model", "recording")
        self.prompts: Dict[str, str] = {}
        self.kinds: List[str] = []

    def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> Any:
        self.kinds.append(task_kind)
        self.prompts[task_kind] = system_prompt
        return self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)


class TestL1AcceptanceIntent(unittest.TestCase):
    def test_normalize_acceptance_criteria_enforces_strength_tags(self) -> None:
        self.assertEqual(
            normalize_acceptance_criteria(["玩家必须能通关。"]),
            ["[HARD] 玩家必须能通关。"],
        )
        self.assertEqual(
            normalize_acceptance_criteria(["[SYS-001-AC1] 状态不超过 3。"]),
            ["[SYS-001-AC1][HARD] 状态不超过 3。"],
        )
        self.assertEqual(
            normalize_acceptance_criteria(["[SYS-001-AC2][target range = 2s~3s] 前摇读条 3 秒内完成。"]),
            ["[SYS-001-AC2][TARGET range=2s~3s] 前摇读条 3 秒内完成。"],
        )
        self.assertEqual(
            normalize_acceptance_criteria(["[ADVISORY] 可加一点尘土粒子。"]),
            ["[ADVISORY] 可加一点尘土粒子。"],
        )
        # 字符串输入与历史无标签条目按保守 HARD 兜底
        self.assertEqual(
            normalize_acceptance_criteria("[NAR-001-AC1] 台词不使用系统代号。"),
            ["[NAR-001-AC1][HARD] 台词不使用系统代号。"],
        )

    def test_normalize_target_with_direction_and_legacy_regex_compatibility(self) -> None:
        # 规范写法：range 在 target 之前
        self.assertEqual(
            normalize_acceptance_criteria(
                ["[AUD-002-AC1][target range = 80ms~150ms target <= 80ms] 压低延迟。"]
            ),
            ["[AUD-002-AC1][TARGET range=80ms~150ms target<=80ms] 压低延迟。"],
        )
        self.assertEqual(
            normalize_acceptance_criteria(
                ["[SYS-003-AC1][TARGET range=45fps~60fps target>=55fps] 常规帧率。"]
            ),
            ["[SYS-003-AC1][TARGET range=45fps~60fps target>=55fps] 常规帧率。"],
        )
        # 误写反序：自动规整为 range 在前
        self.assertEqual(
            normalize_acceptance_criteria(
                ["[ART-001-AC1][TARGET target<=0.5s range=0.5s~1.0s] 缩略辨识。"]
            ),
            ["[ART-001-AC1][TARGET range=0.5s~1.0s target<=0.5s] 缩略辨识。"],
        )
        # 越界/单位冲突：丢弃无效 target，但保留 TARGET range，绝不静默升级 HARD
        self.assertEqual(
            normalize_acceptance_criteria(
                ["[AUD-002-AC1][TARGET range=80ms~150ms target<=200ms] 越界示例。"]
            ),
            ["[AUD-002-AC1][TARGET range=80ms~150ms] 越界示例。"],
        )
        self.assertEqual(
            normalize_acceptance_criteria(
                ["[AUD-002-AC1][TARGET range=80ms~150ms target<=1s] 单位冲突。"]
            ),
            ["[AUD-002-AC1][TARGET range=80ms~150ms] 单位冲突。"],
        )
        # 向后兼容负例：新格式喂给旧正则仍识别为 TARGET，绝不兜底成 HARD
        old_re = re.compile(
            r"^\[(?P<kind>HARD|ADVISORY|TARGET)(?:\s+range\s*=\s*(?P<range>[^\]]+))?\]\s*",
            re.IGNORECASE,
        )
        for sample in (
            "[TARGET range=0.5s~1.0s target<=0.5s] 缩略辨识。",
            "[TARGET range=45fps~60fps target>=55fps] 常规帧率。",
        ):
            m = old_re.match(sample)
            self.assertIsNotNone(m, sample)
            self.assertEqual(m.group("kind").upper(), "TARGET")
            self.assertIn("target", m.group("range"))
            self.assertIsNotNone(TAG_RE.match(sample))

    def test_l1_acceptance_intent_tags_flow_into_reduced_tables_and_handoff(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="delib_accept_intent_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        eng = _make_engine(tmp)
        pid = "accept-intent-flow"
        _prepare_step2_ready(eng, pid)
        rec_narr = _RecordingAdapter(eng.registry._adapters["specialist:narrative"])
        rec_sys = _RecordingAdapter(eng.registry._adapters["specialist:system"])
        rec_art = _RecordingAdapter(eng.registry._adapters["specialist:art"])
        eng.registry._adapters["specialist:narrative"] = rec_narr
        eng.registry._adapters["specialist:system"] = rec_sys
        eng.registry._adapters["specialist:art"] = rec_art

        sess = eng.step3_run_tree_fill(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP3_FILLED)

        # 1) 提示词把验收标准定位为「验收意图」，并要求强度标签与范围；不再教模型写测试脚本
        sys_prompt = rec_sys.prompts.get("step3_fill_system", "")
        for kw in (
            "验收标准写法（L1 输出约定）",
            "验收意图",
            "[HARD]",
            "[TARGET range=min~max]",
            "[ADVISORY]",
            "不是直接执行的测试脚本或检查命令",
            "场景文件路径",
            "UI 精简硬性规定",
            "莫名其妙信息",
        ):
            self.assertIn(kw, sys_prompt)
        world_prompts = [
            prompt
            for rec in (rec_art, rec_narr)
            for kind, prompt in rec.prompts.items()
            if kind == "step3_fill_world_discipline"
        ]
        self.assertTrue(world_prompts)
        for prompt in world_prompts:
            self.assertIn("验收意图", prompt)
            self.assertIn("[HARD]", prompt)
            self.assertIn("[TARGET range=min~max]", prompt)
            self.assertIn("UI 精简硬性规定", prompt)
            self.assertIn("莫名其妙信息", prompt)
        copy_prompt = rec_narr.prompts.get("step3_copywriting", "")
        self.assertIn("scenes[*].acceptance_criteria", copy_prompt)
        self.assertIn("[HARD]", copy_prompt)
        self.assertIn("[TARGET range=min~max]", copy_prompt)
        self.assertIn("UI 精简硬性规定", copy_prompt)
        self.assertIn("同屏元素数", copy_prompt)
        # Step 2 合稿/评审提示词同样带上 UI 精简硬性规定
        self.assertIn("UI 精简硬性规定", UI_SIMPLICITY_HARD_RULE)
        self.assertIn("莫名其妙信息", UI_SIMPLICITY_HARD_RULE)
        self.assertIn("UI 精简硬性规定", _build_merge_rewrite_prompt("v1"))
        self.assertIn("UI 精简硬性规定", _review_instruction("narrative", sess.boundary))

        # 2) 四张纯需求表的每条 AC 都是带强度标签的验收意图；历史无标签/已有标签都被规整
        all_acs: List[str] = []
        for disc in ("system", "narrative", "art", "audio"):
            items = sess.step3.reduced_requirements[disc]["stage_deliverables"]
            self.assertTrue(items, f"{disc} 需求表为空")
            for item in items:
                self.assertIn("acceptance_criteria", item)
                for ac in item["acceptance_criteria"]:
                    self.assertRegex(ac, TAG_RE, f"{disc}/{item.get('req_id')}: {ac!r}")
                    all_acs.append(ac)
        self.assertTrue(any(ac.startswith("[HARD] ") or "][HARD] " in ac for ac in all_acs))
        self.assertTrue(any("][TARGET range=" in ac or ac.startswith("[TARGET range=") for ac in all_acs))
        self.assertTrue(any("][ADVISORY] " in ac or ac.startswith("[ADVISORY] ") for ac in all_acs))
        self.assertTrue(any("只保留玩家当下" in ac for ac in all_acs))
        # 原有 [REQ-ACn] 前缀 + 新标签共存
        self.assertTrue(any(re.match(r"^\[[A-Za-z0-9_.-]+-AC\d+\]\[HARD\] ", ac) for ac in all_acs))

        # 3) 体检与冻结交接包沿用现有字段格式，标签随 YAML 落盘
        rec_aud = _RecordingAdapter(eng.registry._adapters["post_write_auditor"])
        eng.registry._adapters["post_write_auditor"] = rec_aud
        sess, report = eng.step4_run_audit(pid)
        self.assertTrue(report.passed)
        aud_prompt = rec_aud.prompts.get("step4_experience_audit", "")
        self.assertIn("UI 精简硬性规定", aud_prompt)
        self.assertIn("莫名其妙信息", aud_prompt)
        self.assertIn("精简可读", aud_prompt)
        sess, out_dir, sha = eng.step5_freeze_handoff(pid, approved_by="accept-intent-test")
        self.assertTrue(bool(sha))
        nar_yaml = yaml.safe_load(
            (Path(out_dir) / "requirements" / "narrative_requirements.yaml").read_text(encoding="utf-8")
        )
        self.assertTrue(nar_yaml["stage_deliverables"])
        for item in nar_yaml["stage_deliverables"]:
            for ac in item["acceptance_criteria"]:
                self.assertRegex(ac, TAG_RE)
        sys_yaml = yaml.safe_load(
            (Path(out_dir) / "requirements" / "system_requirements.yaml").read_text(encoding="utf-8")
        )
        for item in sys_yaml["stage_deliverables"]:
            for ac in item["acceptance_criteria"]:
                self.assertRegex(ac, TAG_RE)


if __name__ == "__main__":
    unittest.main()

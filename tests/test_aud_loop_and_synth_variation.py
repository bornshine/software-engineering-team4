"""AUD 循环时长契约口径 + 合成器确定性变体回归测试。

覆盖：
1. se_contracts.context 的 AUD binary_rule 统一「0.5~30s、loop 可表达 30 秒、不要求单文件 >30s」。
2. execution_plane.asset_synth 对同 req 内相同 (duration_sec, kind) 的不同 asset 生成不同 SHA
   但同长度合法 WAV；同一 asset 重复生成 SHA 稳定；30s 上限保留且 loop 元数据不被破坏。
3. L3 REVIEW_INSTRUCTIONS 与 L2 QA sys prompt 均包含循环 AC 口径。
"""

from __future__ import annotations

import hashlib
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import yaml

from execution_plane.asset_synth import materialize_assets
from execution_plane.service import REVIEW_INSTRUCTIONS
from orchestrator.verifier.level2_qa import build_l2_review_messages
from se_contracts.context import build_output_contract
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import ArtifactManifest, Level1Report, TaskKind, TaskRecord

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
REQ_ID = "REQ-AUDIO-SCN-002-001"
SCOPE = f"game/assets/audio/{REQ_ID.lower()}/"


def _aud_task() -> TaskRecord:
    return TaskRecord(
        task_id=REQ_ID,
        title="AUD 循环契约",
        kind=TaskKind.AUD,
        dev_stage="DEV_STAGE_2",
        role="ROLE_AUD",
        req_id=REQ_ID,
        priority="P0",
        depends_on=[],
        writable_paths=[SCOPE],
    )


def _ctx() -> dict:
    return {
        "kind": "AUD",
        "task_id": REQ_ID,
        "writable_paths": [SCOPE],
        "requirement": {"req_id": REQ_ID, "trigger_event_ids": []},
        "discipline_global_constraints": {},
    }


def _write_index(workdir: Path, items: list[dict]) -> Path:
    idx = workdir / SCOPE / "index.yaml"
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text(yaml.safe_dump({"items": items}, allow_unicode=True), encoding="utf-8")
    return idx


def _materialize(workdir: Path) -> ArtifactManifest:
    return materialize_assets(
        kind="AUD",
        ctx=_ctx(),
        workdir=workdir,
        manifest=ArtifactManifest(task_id=REQ_ID, attempt=1, files=[]),
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _wav_info(path: Path) -> tuple[int, int, int, int]:
    raw = path.read_bytes()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    with wave.open(str(path), "rb") as wf:
        return wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()


class TestAudLoopContractAndSynthVariation(unittest.TestCase):
    def test_context_aud_binary_rule_unifies_loop_and_30s_cap(self) -> None:
        rule = build_output_contract(_aud_task())["binary_rule"]
        self.assertIn("0.5~30", rule)
        self.assertIn("loop 可表达 30 秒", rule)
        self.assertIn("不要求单文件 >30s", rule)
        self.assertIn("duration_sec=30.0", rule)
        self.assertIn("loop_config", rule)
        # 安全边界保留
        self.assertIn("严禁手写 WAV 字节", rule)
        self.assertIn("确定性资产合成器", rule)

    def test_same_duration_and_kind_different_assets_get_distinct_stable_sha(self) -> None:
        items = [
            {
                "asset_id": f"{REQ_ID}-A01",
                "file": f"{SCOPE}{REQ_ID.lower()}_01.wav",
                "kind": "ambience",
                "duration_sec": 3.0,
                "loop": True,
                "intent": "循环环境声",
                "binds": {"event_trigger": {"event_id": "EVT_SCN_START"}},
            },
            {
                "asset_id": f"{REQ_ID}-A02",
                "file": f"{SCOPE}{REQ_ID.lower()}_05.wav",
                "kind": "ambience",
                "duration_sec": 3.0,
                "loop": True,
                "intent": "另一条循环环境声",
                "binds": {"event_trigger": {"event_id": "EVT_SCN_END"}},
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wd1 = root / "run1"
            _write_index(wd1, items)
            m1 = _materialize(wd1)
            by_rel = {f.path: f.sha256 for f in m1.files}
            p1 = wd1 / items[0]["file"]
            p2 = wd1 / items[1]["file"]
            self.assertEqual(len(by_rel[items[0]["file"]]), 64)
            self.assertNotEqual(_sha(p1), _sha(p2))
            self.assertNotEqual(by_rel[items[0]["file"]], by_rel[items[1]["file"]])

            for p in (p1, p2):
                ch, sw, rate, frames = _wav_info(p)
                self.assertEqual((ch, sw, rate), (1, 2, 16000))
                self.assertAlmostEqual(frames / float(rate), 3.0, places=2)
                with wave.open(str(p), "rb") as wf:
                    first = struct.unpack("<h", wf.readframes(1))[0]
                self.assertLessEqual(abs(first), 32766)

            # 同一 asset_id 同参数重跑 SHA 稳定
            sha1_first = _sha(p1)
            sha2_first = _sha(p2)
            _materialize(wd1)
            self.assertEqual(_sha(p1), sha1_first)
            self.assertEqual(_sha(p2), sha2_first)

            # 全新工作目录同输入再生成，SHA 也稳定（不依赖 mtime/路径随机性）
            wd2 = root / "run2"
            _write_index(wd2, items)
            _materialize(wd2)
            self.assertEqual(_sha(wd2 / items[0]["file"]), sha1_first)
            self.assertEqual(_sha(wd2 / items[1]["file"]), sha2_first)

    def test_long_loop_clamped_to_30s_with_metadata_preserved(self) -> None:
        items = [
            {
                "asset_id": f"{REQ_ID}-B01",
                "file": f"{SCOPE}{REQ_ID.lower()}_bgm.wav",
                "kind": "bgm",
                "duration_sec": 90.0,
                "loop": True,
                "loop_config": {"min_loop_duration_sec": 30},
                "intent": "可无缝循环 30 秒",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp)
            _write_index(wd, items)
            _materialize(wd)
            norm = yaml.safe_load((wd / SCOPE / "index.yaml").read_text(encoding="utf-8"))
            entry = norm["items"][0]
            self.assertEqual(entry["duration_sec"], 30.0)
            self.assertEqual(entry["target_loop_sec"], 90.0)
            self.assertTrue(entry["loop"])
            self.assertEqual(entry["loop_config"]["min_loop_duration_sec"], 30)
            ch, sw, rate, frames = _wav_info(wd / entry["file"])
            self.assertEqual((ch, sw, rate), (1, 2, 16000))
            self.assertAlmostEqual(frames / float(rate), 30.0, places=2)

    def test_review_instructions_and_l2_prompt_document_loop_ac_rule(self) -> None:
        for phrase in (
            "可无缝循环 30 秒",
            "30s",
            "不得要求单文件 >30s",
            "不得因 duration_sec=30.0 判 FAIL",
        ):
            self.assertIn(phrase, REVIEW_INSTRUCTIONS)

        bundle = load_handoff_bundle(FIXTURE)
        task = _aud_task()
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp)
            rel = SCOPE + "index.yaml"
            (wd / SCOPE).mkdir(parents=True, exist_ok=True)
            (wd / rel).write_text("items: []\n", encoding="utf-8")
            msgs = build_l2_review_messages(
                task,
                {"acceptance_criteria": [{"ac_id": f"{REQ_ID}-AC8", "text": "可无缝循环 30 秒"}], "attempt": 1},
                l1,
                wd,
                [rel],
                vision_enabled=False,
            )
        sys_prompt = msgs[0]["content"]
        for phrase in (
            "可无缝循环 30 秒",
            "loop=true",
            "30s",
            "不得要求单文件 >30s",
            "不得因 duration_sec=30.0 判 FAIL",
        ):
            self.assertIn(phrase, sys_prompt)
        # 真实音频缺陷仍须判 FAIL 的边界保留
        self.assertIn("不要仅因自动化合成资产并非人工精绘位图或数分钟录音室母带而判 FAIL", sys_prompt)


if __name__ == "__main__":
    unittest.main()

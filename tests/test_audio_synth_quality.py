"""Quality, semantic diversity, and contract tests for execution_plane.asset_synth audio synthesis."""

from __future__ import annotations

import io
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import yaml

from execution_plane._service_produce import _inspect_wav_telemetry
from execution_plane.asset_synth import (
    classify_audio_category,
    materialize_assets,
    synthesize_single_asset,
    synthesize_wav_bytes,
    wav_item_qualifies,
)
from se_contracts.schemas import ArtifactManifest


def _decode_wav(data: bytes) -> tuple[int, int, int, list[int]]:
    with wave.open(io.BytesIO(data), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        nf = wf.getnframes()
        raw = wf.readframes(nf)
    samples = list(struct.unpack(f"<{nf * ch}h", raw))
    return ch, sw, sr, samples


def _rms(seg: list[int]) -> float:
    if not seg:
        return 0.0
    return math.sqrt(sum(s * s for s in seg) / float(len(seg)))


def _zcr_hz(seg: list[int], sr: int) -> float:
    if len(seg) < 2:
        return 0.0
    crossings = 0
    prev = seg[0]
    for s in seg[1:]:
        if (prev < 0 <= s) or (prev >= 0 > s):
            crossings += 1
        prev = s
    dur = len(seg) / float(sr)
    return (crossings / 2.0) / dur if dur > 0 else 0.0


def _onset_ms(samples: list[int], sr: int, thresh_ratio: float = 0.005) -> float:
    thresh = int(32768 * thresh_ratio)
    for i, s in enumerate(samples):
        if abs(s) >= thresh:
            return (i / float(sr)) * 1000.0
    return float("inf")


class TestAudioSynthQuality(unittest.TestCase):
    def test_semantic_classifier_en_and_zh(self) -> None:
        cases = [
            ({"asset_id": "SFX_COIN", "intent": "拾取金币得分"}, "coin"),
            ({"asset_id": "SFX_HIT_01", "title": "combo hit reward"}, "coin"),
            ({"asset_id": "SFX_HAMMER", "intent": "锤子敲击拍点"}, "hammer"),
            ({"asset_id": "SFX_BEAT", "description": "metronome tick impact"}, "hammer"),
            ({"asset_id": "SFX_MISS", "intent": "漏拍卡壳失误"}, "miss"),
            ({"asset_id": "SFX_DENIED", "description": "insufficient gold error"}, "miss"),
            ({"asset_id": "SFX_UPGRADE", "intent": "升级解锁通关结算"}, "upgrade"),
            ({"asset_id": "SFX_WIN", "title": "victory fanfare"}, "upgrade"),
            ({"asset_id": "SFX_PAUSE", "title": "暂停菜单按钮"}, "ui"),
            ({"asset_id": "BGM_MAIN", "kind": "bgm", "intent": "主旋律循环"}, "bgm"),
            ({"asset_id": "AMB_RAIN", "kind": "ambience", "intent": "雨声氛围"}, "ambience"),
            ({"asset_id": "SFX_HAMMER_HIT", "title": "hammer strike hit"}, "hammer"),
        ]
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(classify_audio_category(**kwargs), expected)

    def test_all_categories_valid_header_duration_peak_dc_onset(self) -> None:
        cases = [
            ("coin", 0.45, {"asset_id": "AUD-COIN", "kind": "sfx", "intent": "金币拾取"}),
            ("hammer", 0.35, {"asset_id": "AUD-HAMMER", "kind": "sfx", "intent": "锤子打击"}),
            ("miss", 0.60, {"asset_id": "AUD-MISS", "kind": "sfx", "intent": "漏拍卡壳"}),
            ("upgrade", 0.85, {"asset_id": "AUD-UPG", "kind": "sfx", "intent": "升级通关"}),
            ("ui", 0.25, {"asset_id": "AUD-UI", "kind": "sfx", "intent": "暂停按钮"}),
            ("bgm", 4.00, {"asset_id": "AUD-BGM", "kind": "bgm", "intent": "主旋律 120bpm"}),
            ("ambience", 3.00, {"asset_id": "AUD-AMB", "kind": "ambience", "intent": "雨夜环境氛围"}),
            ("tone", 0.80, {"asset_id": "", "kind": "", "intent": ""}),
        ]
        rendered: dict[str, bytes] = {}
        for label, dur, meta in cases:
            with self.subTest(category=label):
                wav = synthesize_wav_bytes(duration_sec=dur, **meta)
                rendered[label] = wav
                ch, sw, sr, samples = _decode_wav(wav)
                self.assertEqual(ch, 1)
                self.assertEqual(sw, 2)
                self.assertGreaterEqual(sr, 22050)
                actual_dur = len(samples) / float(sr)
                self.assertAlmostEqual(actual_dur, dur, delta=0.02)

                peak = max(abs(s) for s in samples)
                self.assertGreater(peak, int(0.70 * 32767))
                self.assertLess(peak, 32700)

                dc = sum(samples) / float(len(samples))
                self.assertLess(abs(dc), 50.0)

                # All cues pass fast onset (< 150ms; SFX crisp < 20ms)
                onset = _onset_ms(samples, sr)
                self.assertLess(onset, 150.0)
                if meta["kind"] == "sfx":
                    self.assertLess(onset, 20.0)

        # Every category produces distinct audio bytes
        self.assertEqual(len(set(rendered.values())), len(rendered))

    def test_musical_dynamics_and_spectral_richness_vs_pure_sine(self) -> None:
        # Coin ascends in pitch
        coin_wav = synthesize_wav_bytes(duration_sec=0.45, asset_id="COIN_1", kind="sfx", intent="coin reward")
        _, _, sr, coin_s = _decode_wav(coin_wav)
        z_early = _zcr_hz(coin_s[int(0.01 * sr):int(0.07 * sr)], sr)
        z_late = _zcr_hz(coin_s[int(0.18 * sr):int(0.32 * sr)], sr)
        self.assertGreater(z_late, z_early * 1.15)

        # Miss descends in pitch
        miss_wav = synthesize_wav_bytes(duration_sec=0.50, asset_id="MISS_1", kind="sfx", intent="miss jam error")
        _, _, sr, miss_s = _decode_wav(miss_wav)
        mz_early = _zcr_hz(miss_s[int(0.01 * sr):int(0.11 * sr)], sr)
        mz_late = _zcr_hz(miss_s[int(0.18 * sr):int(0.30 * sr)], sr)
        self.assertLess(mz_late, mz_early * 0.90)

        # Hammer has punchy transient followed by rapid decay
        ham_wav = synthesize_wav_bytes(duration_sec=0.35, asset_id="HAM_1", kind="sfx", intent="hammer strike")
        _, _, sr, ham_s = _decode_wav(ham_wav)
        rms_head = _rms(ham_s[:int(0.04 * sr)])
        rms_tail = _rms(ham_s[int(0.20 * sr):])
        self.assertGreater(rms_head, rms_tail * 2.5)

        # Upgrade ascends across multiple chord tones
        upg_wav = synthesize_wav_bytes(duration_sec=0.80, asset_id="UPG_1", kind="sfx", intent="upgrade victory")
        _, _, sr, upg_s = _decode_wav(upg_wav)
        uz_start = _zcr_hz(upg_s[int(0.01 * sr):int(0.10 * sr)], sr)
        uz_end = _zcr_hz(upg_s[int(0.45 * sr):int(0.65 * sr)], sr)
        self.assertGreater(uz_end, uz_start * 1.35)

        # BGM has dynamic rhythmic contrast across windows (far richer than pure steady sine)
        bgm_wav = synthesize_wav_bytes(duration_sec=4.0, asset_id="BGM_1", kind="bgm", intent="theme loop", bpm=120)
        _, _, sr, bgm_s = _decode_wav(bgm_wav)
        win = int(0.125 * sr)
        win_rms = [_rms(bgm_s[i:i + win]) for i in range(0, len(bgm_s) - win, win)]
        win_zcr = [_zcr_hz(bgm_s[i:i + win], sr) for i in range(0, len(bgm_s) - win, win)]
        self.assertGreater(max(win_rms) / max(1.0, min(win_rms)), 1.5)
        self.assertGreater(max(win_zcr) - min(win_zcr), 180.0)

        # Different BPM produces different BGM waveform
        bgm_fast = synthesize_wav_bytes(duration_sec=4.0, asset_id="BGM_1", kind="bgm", intent="theme loop", bpm=144)
        self.assertNotEqual(bgm_wav, bgm_fast)

        # Ambience is NOT a single-frequency sine beep
        amb_wav = synthesize_wav_bytes(duration_sec=2.5, asset_id="AMB_1", kind="ambience", intent="wind rain ambience")
        _, _, sr, amb_s = _decode_wav(amb_wav)
        az = [_zcr_hz(amb_s[i:i + int(0.25 * sr)], sr) for i in range(0, len(amb_s) - int(0.25 * sr), int(0.25 * sr))]
        self.assertGreater(len(set(round(v, 0) for v in az)), 3)

    def test_sample_rate_gain_db_determinism_and_telemetry(self) -> None:
        # Explicit sample rate respected
        w16 = synthesize_wav_bytes(duration_sec=0.5, freq_hz=440.0, sample_rate=16000)
        _, _, sr16, s16 = _decode_wav(w16)
        self.assertEqual(sr16, 16000)
        self.assertEqual(len(s16), 8000)

        # Deterministic repeatability
        a = synthesize_wav_bytes(duration_sec=0.4, asset_id="DET-1", kind="sfx", intent="coin")
        b = synthesize_wav_bytes(duration_sec=0.4, asset_id="DET-1", kind="sfx", intent="coin")
        self.assertEqual(a, b)

        # gain_db lowers or safely clamps peak (< 32700)
        quiet = synthesize_wav_bytes(duration_sec=0.4, asset_id="G1", kind="sfx", intent="coin", gain_db=-6.0)
        loud = synthesize_wav_bytes(duration_sec=0.4, asset_id="G1", kind="sfx", intent="coin", gain_db=12.0)
        _, _, _, sq = _decode_wav(quiet)
        _, _, _, sl = _decode_wav(loud)
        self.assertLess(max(abs(x) for x in sq), max(abs(x) for x in sl))
        self.assertLess(max(abs(x) for x in sl), 32700)

        # Drift signature preserved
        drift = synthesize_wav_bytes(duration_sec=1.5, freq_hz=220.0, freq_end_hz=660.0, drift_period_sec=1.5)
        _, _, sr_d, sd = _decode_wav(drift)
        self.assertAlmostEqual(len(sd) / float(sr_d), 1.5, delta=0.02)
        self.assertLess(max(abs(x) for x in sd), 32700)

        # Full compatibility with _inspect_wav_telemetry & wav_item_qualifies & materialize_assets
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx_rel = "game/assets/audio/aud-q1/index.yaml"
            idx_path = root / idx_rel
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            idx_path.write_text(
                yaml.safe_dump(
                    {
                        "items": [
                            {"asset_id": "S_COIN", "file": "coin.wav", "kind": "sfx", "duration_sec": 0.4, "intent": "金币得分"},
                            {"asset_id": "S_HIT", "file": "hammer.wav", "kind": "sfx", "duration_sec": 0.3, "intent": "锤击节拍 120bpm"},
                            {"asset_id": "S_MISS", "file": "miss.wav", "kind": "sfx", "duration_sec": 0.5, "intent": "漏拍失败"},
                            {"asset_id": "B_MAIN", "file": "bgm.wav", "kind": "bgm", "duration_sec": 4.0, "intent": "主旋律循环 124bpm"},
                        ]
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            ctx = {
                "kind": "AUD",
                "task_id": "AUD-Q1",
                "writable_paths": ["game/assets/audio/aud-q1/"],
                "requirement": {"req_id": "AUD-Q1", "trigger_event_ids": ["EVT_COIN"]},
                "discipline_global_constraints": {},
            }
            manifest = materialize_assets(
                kind="AUD",
                ctx=ctx,
                workdir=root,
                manifest=ArtifactManifest(task_id="AUD-Q1", attempt=1, files=[]),
            )
            files_payload = [{"path": f.path} for f in manifest.files]
            tel = _inspect_wav_telemetry(files_payload, root)
            self.assertIsNotNone(tel)
            self.assertTrue(tel["passed"], tel)
            self.assertEqual(tel["warnings"], [], tel)
            self.assertEqual(tel["wav_count"], 4)

            for item in yaml.safe_load(idx_path.read_text(encoding="utf-8"))["items"]:
                ok, reasons = wav_item_qualifies(root / item["file"], float(item["duration_sec"]))
                self.assertTrue(ok, reasons)

            # synthesize_single_asset backward compatibility
            single_path = synthesize_single_asset(
                {"asset_id": "ONE_UP", "file": "game/assets/audio/aud-q1/one_up.wav", "duration_sec": 0.6, "intent": "升级奖励"},
                kind="AUD",
                workdir=root,
            )
            self.assertTrue(single_path.is_file())
            ok, reasons = wav_item_qualifies(single_path, 0.6)
            self.assertTrue(ok, reasons)


if __name__ == "__main__":
    unittest.main()

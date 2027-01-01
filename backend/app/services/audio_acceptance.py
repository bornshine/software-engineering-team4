"""Reproducible WAV measurements for clauses such as `cue 时长 >= 250 ms`."""

from __future__ import annotations

import math
import operator
import re
import struct
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any


_METRICS = {
    "时长": "seconds", "duration": "seconds",
    "pcm16 峰值": "pcm16_peak", "pcm16_peak": "pcm16_peak",
    "pcm16 rms": "pcm16_rms", "pcm16_rms": "pcm16_rms",
}
_COMPARE = {
    "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
    "=": operator.eq, "==": operator.eq,
}
_OPERATOR_ALIASES = {"≤": "<=", "≥": ">=", "不少于": ">=", "不超过": "<=", "大于": ">", "小于": "<", "等于": "="}
_ASSET = r"`?(?P<{group}>[a-zA-Z0-9_][a-zA-Z0-9_.-]*)`?"
_CLAUSE = re.compile(
    _ASSET.format(group="asset")
    + r"\s*(?:的\s*)?(?P<metric>时长|duration|pcm16\s+峰值|pcm16\s+rms|pcm16_peak|pcm16_rms)"
      r"\s*(?P<comparison><=|>=|==|[<>=≤≥]|不少于|不超过|大于|小于|等于)\s*"
      r"(?:(?P<quantity>\d+(?:\.\d+)?)\s*(?P<unit>毫秒|秒|ms|s)?|"
    + _ASSET.format(group="reference") + r")",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class AudioRule:
    requirement_id: str
    asset_id: str
    metric: str
    comparison: str
    threshold: float | str


def frozen_audio_rules(clauses: list[dict[str, Any]]) -> list[AudioRule]:
    rules: list[AudioRule] = []
    for clause in clauses:
        if not isinstance(clause, dict) or clause.get("discipline") != "audio" or not clause.get("id"):
            continue
        for segment in re.split(r"[；;\n]", str(clause.get("text") or "")):
            match = _CLAUSE.fullmatch(segment.strip().rstrip("。"))
            if match is None:
                continue
            asset, metric_name, comparison, quantity, unit, reference = match.groups()
            metric = _METRICS[" ".join(metric_name.lower().split())]
            if reference is not None:
                threshold = reference
            else:
                if bool(unit) != (metric == "seconds"):
                    continue
                threshold = float(quantity) / (1000 if unit and unit.lower() in {"毫秒", "ms"} else 1)
                if not math.isfinite(threshold):
                    continue
            rules.append(AudioRule(clause["id"], asset, metric, _OPERATOR_ALIASES.get(comparison, comparison), threshold))
    return list(dict.fromkeys(rules))


def measure_wav(path: Path) -> dict[str, float | int | None]:
    with wave.open(str(path), "rb") as wav:
        frames = wav.getnframes()
        seconds = frames / wav.getframerate()
        pcm16 = wav.getsampwidth() == 2
        remaining = frames
        frame_bytes = wav.getsampwidth() * wav.getnchannels()
        peak = square_sum = sample_count = 0
        while remaining:
            count = min(remaining, 65536)
            data = wav.readframes(count)
            if len(data) != count * frame_bytes:
                raise wave.Error("PCM data shorter than the WAV header declares")
            remaining -= count
            if pcm16:
                for (sample,) in struct.iter_unpack("<h", data):
                    peak = max(peak, abs(sample))
                    square_sum += sample * sample
                    sample_count += 1
        return {
            "seconds": seconds,
            "pcm16_peak": peak if sample_count else None,
            "pcm16_rms": math.sqrt(square_sum / sample_count) if sample_count else None,
        }


def verify_audio_rules(
    rules: list[AudioRule], facts_by_path: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, str]], list[str], list[str]]:
    by_id = {asset_id: (path, facts) for path, facts in facts_by_path.items() for asset_id in facts["asset_ids"]}
    failures: list[dict[str, str]] = []
    verified: list[str] = []
    pending: list[str] = []
    for rule in rules:
        path, facts = by_id.get(rule.asset_id, ("", {}))
        actual = facts.get(rule.metric)
        reference = rule.threshold if isinstance(rule.threshold, str) else None
        other_path, other_facts = by_id.get(reference, ("", {})) if reference else ("", {})
        expected = other_facts.get(rule.metric) if reference else rule.threshold
        if actual is None or expected is None:
            pending.append(f"{rule.requirement_id} · {rule.asset_id} 的 {rule.metric} 缺少可核对的 WAV 测量，待复核。")
            continue
        expected_text = (
            f"{reference} 实测 {expected:.6g}（{other_path}，SHA-256 {other_facts['sha256']}）"
            if reference else f"{expected:.6g}"
        )
        evidence = (
            f"{rule.asset_id} 的 {rule.metric} 实测 {actual:.6g}，要求 {rule.comparison} {expected_text}"
            f"（{path}，SHA-256 {facts['sha256']}）。"
        )
        if _COMPARE[rule.comparison](actual, expected):
            verified.append(f"{rule.requirement_id} · {evidence}")
        else:
            failures.append({
                "file": path, "requirement_id": rule.requirement_id,
                "severity": "error", "evidence": evidence, "text": evidence,
            })
    return failures, verified, pending

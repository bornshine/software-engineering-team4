"""SYS 数值接地最小版（P0-3）：确定性、零模型调用。

问题：SYS transitions 表达不了连续量时，场景作者发明需求外数值、生产者猜
常量、L2 QA 按真实标准打回，三方口径不一致。数值单一事实源约定此前只在
提示词里，无确定性校验。

本模块：
1. 从 handoff/契约文本提取数值注册表（值 -> 出处列表）；
2. 扫描场景/SYS 产物中的裸数值，无出处数值给出提示级/检查级结果；
3. 不全局硬禁：白名单结构数值（0/1/索引/尺寸/版本号等）豁免，阈值可配；
   默认 mode="warn"（提示级，不挡通过），配置 mode="fail" 升硬拒。

check_id 注册在 se_contracts/check_registry.py 的 EXTENDED_CHECKS
（SYS.NUMERIC.GROUNDING），执行接入在 se_contracts/level1.py 的 SYS 分支。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

# 裸数值：不匹配标识符内部数字（ST_FOO_2 / SYS-002 / REQ-ART-001-2）、
# 十六进制色值（#E8C547）、版本号链（1.2.3 的中段）。
_NUMBER_RE = re.compile(
    r"(?<![\w#.\-])(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![\w]|\.\d)"
)
_HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{3,8}\b")

# 结构键：这些键的值是尺寸/索引/版本等结构数值，豁免接地要求。
DEFAULT_STRUCTURAL_KEYS = frozenset({
    "width", "height", "size_px", "size", "x", "y", "cx", "cy", "rx", "ry",
    "index", "idx", "version", "schema_version", "attempt", "frame",
    "step", "step_index", "order", "priority", "count", "length",
    "offset", "port", "seed", "id", "line", "column", "fps",
})

# 尺寸单位后缀：16px / 1.5em 等是排版尺寸，不是玩法数值。
_SIZE_UNIT_RE = re.compile(r"^\s*(px|em|rem|pt|vw|vh)\b")


@dataclass
class NumericGroundingConfig:
    """数值接地配置。mode: warn=提示级（默认）/ fail=硬拒 / off=关闭。"""

    mode: str = "warn"
    whitelist_values: Set[float] = field(default_factory=lambda: {0.0, 1.0, -1.0, 2.0})
    structural_keys: Set[str] = field(default_factory=lambda: set(DEFAULT_STRUCTURAL_KEYS))
    # 派生换算因子：产物值 ×/÷ 因子后能在注册表找到出处即视为接地
    # （如注册表 0.5 与产物 50 百分比、注册表 2.5 秒与产物 2500 毫秒）。
    derived_factors: Tuple[float, ...] = (100.0, 1000.0)
    max_findings: int = 50

    @classmethod
    def from_env(cls, mode: Optional[str] = None) -> "NumericGroundingConfig":
        resolved = (mode or os.environ.get("SE_NUMERIC_GROUNDING_MODE") or "warn").strip().lower()
        if resolved not in ("warn", "fail", "off"):
            resolved = "warn"
        return cls(mode=resolved)


def _iter_numbers(text: str) -> Iterable[Tuple[float, str, int]]:
    """产出 (值, 原文, 起始偏移)；跳过色值与标识符内数字。"""
    masked = _HEX_COLOR_RE.sub(lambda m: " " * len(m.group(0)), text)
    for m in _NUMBER_RE.finditer(masked):
        raw = m.group(1)
        try:
            value = float(raw)
        except ValueError:
            continue
        yield value, raw, m.start(1)


def extract_numbers(text: str) -> List[float]:
    return [v for v, _, _ in _iter_numbers(str(text or ""))]


def _collect_texts(obj: Any, out: List[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, Mapping):
        for v in obj.values():
            _collect_texts(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_texts(v, out)
    elif hasattr(obj, "model_dump"):
        _collect_texts(obj.model_dump(mode="json"), out)


def build_numeric_registry(
    sources: Mapping[str, Any],
) -> Dict[float, List[str]]:
    """从 {出处标签: 文本或可递归展开的对象} 建数值注册表：值 -> 出处列表。"""
    registry: Dict[float, List[str]] = {}
    for label, payload in sources.items():
        texts: List[str] = []
        _collect_texts(payload, texts)
        for text in texts:
            for value in extract_numbers(text):
                bucket = registry.setdefault(value, [])
                if label not in bucket:
                    bucket.append(label)
    return registry


def collect_registry_from_bundle(bundle: Any, session: Any = None) -> Dict[float, List[str]]:
    """从冻结 handoff（+ 会话契约）提取数值注册表，数值单一事实源。

    出处按段标注（system/art/.../gdd/canon），便于反馈指出数值应回哪段找。
    """
    sources: Dict[str, Any] = {}
    for label, attr in (
        ("gdd", "master_gdd_markdown"),
        ("system", "system_requirements"),
        ("narrative", "narrative_requirements"),
        ("art", "art_requirements"),
        ("audio", "audio_requirements"),
        ("canon", "canon_registry"),
        ("adr", "adr_records"),
    ):
        payload = getattr(bundle, attr, None)
        if payload is not None:
            sources[f"handoff.{label}"] = payload
    raw_texts = getattr(bundle, "raw_searchable_texts", None)
    if raw_texts:
        sources["handoff.raw"] = list(raw_texts)
    if session is not None:
        contract = getattr(session, "state_events", None)
        if contract is not None:
            sources["session.state_events"] = contract
    return build_numeric_registry(sources)


def _is_grounded(value: float, registry: Mapping[float, List[str]],
                 config: NumericGroundingConfig) -> Optional[str]:
    """返回接地说明（出处或派生换算），无出处返回 None。"""
    if value in registry:
        return ",".join(registry[value][:3])
    if -value in registry:
        return f"负值派生自 {','.join(registry[-value][:3])}"
    for factor in config.derived_factors:
        for candidate in (value * factor, value / factor if factor else None):
            if candidate is not None and candidate in registry:
                return f"×/÷{factor:g} 派生自 {','.join(registry[candidate][:3])}"
    return None


def _structural_context(line: str, start_in_line: int, config: NumericGroundingConfig) -> bool:
    """数值出现在结构键的值位 / 数组索引位 / 尺寸单位前时豁免。"""
    before = line[:start_in_line]
    # 数组索引 arr[3] / [3]
    if before.rstrip().endswith("["):
        return True
    # key: value / key = value / "key": value（取最近一个键名）
    m = re.search(r'["\']?([A-Za-z_][\w]*)["\']?\s*[:=]\s*[\[{]?\s*-?$', before)
    if m and m.group(1).lower() in config.structural_keys:
        return True
    return False


def scan_numeric_grounding(
    artifacts: Mapping[str, str],
    registry: Mapping[float, List[str]],
    config: Optional[NumericGroundingConfig] = None,
) -> Dict[str, Any]:
    """扫描 {路径: 文本} 产物中的裸数值，返回接地评估结果。

    findings 每项含 path/value/raw/line/context/feedback，可直接回给生产者：
    要么把数值写回 handoff/契约（单一事实源），要么改用已声明数值。
    """
    cfg = config or NumericGroundingConfig()
    findings: List[Dict[str, Any]] = []
    scanned = 0
    grounded = 0
    exempt = 0
    if cfg.mode == "off":
        return {"mode": "off", "passed": True, "registry_size": len(registry),
                "scanned_count": 0, "grounded_count": 0, "exempt_count": 0,
                "findings": []}
    for path in sorted(artifacts):
        text = str(artifacts[path] or "")
        lines = text.splitlines()
        line_starts: List[int] = []
        pos = 0
        for line in lines:
            line_starts.append(pos)
            pos += len(line) + 1
        for value, raw, offset in _iter_numbers(text):
            scanned += 1
            if value in cfg.whitelist_values:
                exempt += 1
                continue
            # 定位行号与行内偏移
            line_no = 0
            for i, start in enumerate(line_starts):
                if start <= offset:
                    line_no = i
                else:
                    break
            line = lines[line_no] if lines else ""
            col = offset - (line_starts[line_no] if line_starts else 0)
            after = line[col + len(raw):col + len(raw) + 8]
            if _SIZE_UNIT_RE.match(after) or _structural_context(line, col, cfg):
                exempt += 1
                continue
            source = _is_grounded(value, registry, cfg)
            if source:
                grounded += 1
                continue
            if len(findings) < cfg.max_findings:
                findings.append({
                    "path": path,
                    "value": value,
                    "raw": raw,
                    "line": line_no + 1,
                    "context": line.strip()[:160],
                    "severity": "error" if cfg.mode == "fail" else "warning",
                    "feedback": (
                        f"数值 {raw} 在 handoff/契约数值注册表中无出处（{path}:{line_no + 1}）。"
                        "把该数值声明回需求/契约（单一事实源），或改用已声明数值；"
                        "不要在场景/代码里发明阈值、时长或惩罚量。"
                    ),
                })
    return {
        "mode": cfg.mode,
        "passed": not (cfg.mode == "fail" and findings),
        "registry_size": len(registry),
        "scanned_count": scanned,
        "grounded_count": grounded,
        "exempt_count": exempt,
        "findings": findings,
    }


def registry_to_jsonable(registry: Mapping[float, List[str]]) -> Dict[str, List[str]]:
    """注册表序列化（证据/调试用，键转字符串）。"""
    return {repr(k): list(v) for k, v in sorted(registry.items())}


def _self_check() -> None:  # pragma: no cover - 手工冒烟
    reg = build_numeric_registry({"handoff.system": "按压满 2.5 秒触发，惩罚 30 点。"})
    print(json.dumps(scan_numeric_grounding(
        {"scene.yaml": "hold_sec: 2.5\npenalty: 45\nframe: 12\n"}, reg),
        ensure_ascii=False, indent=2))


if __name__ == "__main__":  # pragma: no cover
    _self_check()

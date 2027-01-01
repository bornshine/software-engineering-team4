#!/usr/bin/env python3
"""Item 44/45 Wave 0 影响面矩阵检查（只读）。

读取 ``git diff --name-only HEAD``（只读，绝不写仓库），按以下规则产生告警：

1. 改动 ``execution_plane/`` 下非测试文件：必须同时在 ``tests/`` 下有变更，
   或在提交说明里显式声明豁免（``IMPACT_EXEMPT: <原因>`` / ``[impact-exempt]``）。
2. 改动 ``se_contracts/level2_qa.py``、``se_contracts/templates/*``、
   ``plugins/engines/*/plugin.py``、``engine_plugins/builtin/*/plugin.py``：
   必须同时命中对应的引擎 / parity 测试清单（同一次 diff 内包含相应测试文件变更）。

默认只告警（exit 0）；``--strict`` 时存在告警则 exit 1。
可用 ``--changed-files`` 覆盖 git diff（供测试/离线使用）。

标准库 only。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]

EXEMPTION_RE = re.compile(
    r"(?:\[impact-exempt\]|impact[-_ ]?exempt\s*[:：]|豁免\s*[:：]\s*execution_plane)",
    re.IGNORECASE,
)

#: 敏感文件 -> 期望在同一 diff 中命中的测试文件名正则清单。
SENSITIVE_TEST_RULES: List[tuple[str, str, tuple[str, ...]]] = [
    (
        "se_contracts/level2_qa.py",
        r"^se_contracts/level2_qa\.py$",
        (
            r"^tests/test_qa_grounding\.py$",
            r"^tests/test_no_false_green\.py$",
            r"^tests/test_invariants_.*\.py$",
            r"^tests/test_.*parity.*\.py$",
            r"^tests/test_item35_.*\.py$",
            r"^tests/test_item38_.*\.py$",
            r"^tests/test_l2_qa_.*\.py$",
        ),
    ),
    (
        "se_contracts/templates/*",
        r"^se_contracts/templates/.*$",
        (
            r"^tests/test_engine_plugins_godot_html\.py$",
            r"^tests/test_engine_plugin_integration\.py$",
            r"^tests/test_item38_batch_c_dual_engine_scaffold\.py$",
            r"^tests/test_e8_smoke_scope\.py$",
            r"^tests/test_no_false_green\.py$",
            r"^tests/test_invariants_.*\.py$",
            r"^tests/test_scaffold_.*\.py$",
        ),
    ),
    (
        "plugins/engines/*/plugin.py",
        r"^plugins/engines/[^/]+/plugin\.py$",
        (
            r"^tests/test_engine_plugins_godot_html\.py$",
            r"^tests/test_engine_plugin_integration\.py$",
            r"^tests/test_item38_batch_c_dual_engine_scaffold\.py$",
            r"^tests/test_no_false_green\.py$",
            r"^tests/test_invariants_.*\.py$",
        ),
    ),
    (
        "engine_plugins/builtin/*/plugin.py",
        r"^engine_plugins/builtin/[^/]+/plugin\.py$",
        (
            r"^tests/test_engine_plugins_godot_html\.py$",
            r"^tests/test_engine_plugin_integration\.py$",
            r"^tests/test_item38_batch_c_dual_engine_scaffold\.py$",
            r"^tests/test_no_false_green\.py$",
            r"^tests/test_invariants_.*\.py$",
        ),
    ),
]

EXECUTION_PLANE_NON_TEST_RE = re.compile(r"^execution_plane/")
_TEST_SEGMENT_RE = re.compile(r"(?:^|/)tests?(?:/|$)|(?:^|/)test_[^/]*\.py$|_test\.py$")


@dataclass
class Finding:
    rule: str
    path: str
    message: str
    expected_tests: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, object]:
        return asdict(self)


def _norm_path(raw: str) -> str:
    text = str(raw or "").strip().strip('"').strip("'")
    text = text.replace("\\", "/")
    root_posix = ROOT.as_posix().rstrip("/")
    if text.lower().startswith(root_posix.lower() + "/"):
        text = text[len(root_posix) + 1 :]
    while text.startswith("./"):
        text = text[2:]
    return re.sub(r"/+", "/", text)


def _is_test_path(rel: str) -> bool:
    return bool(_TEST_SEGMENT_RE.search(rel))


def collect_changed_files(root: Path = ROOT, base: str = "HEAD") -> List[str]:
    """只读读取 ``git diff --name-only <base>``；失败返回空列表。"""
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", base],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    paths = [_norm_path(line) for line in (proc.stdout or "").splitlines()]
    return sorted({p for p in paths if p})


def collect_commit_message(
    root: Path = ROOT,
    *,
    explicit: Optional[str] = None,
    message_file: Optional[str] = None,
) -> str:
    """获取用于豁免声明的提交说明文本（显式参数 > env > COMMIT_EDITMSG）。"""
    if explicit:
        return str(explicit)
    env_msg = str(os.environ.get("SE_IMPACT_MATRIX_MESSAGE") or "").strip()
    if env_msg:
        return env_msg
    if message_file:
        try:
            return Path(message_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
    candidate = Path(root) / ".git" / "COMMIT_EDITMSG"
    if candidate.is_file():
        try:
            return candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
    return ""


def evaluate_impact(changed_paths: Iterable[str], message: str = "") -> List[Finding]:
    """按影响面矩阵规则评估变更文件列表，返回告警 findings。"""
    paths = sorted({_norm_path(p) for p in changed_paths if _norm_path(p)})
    path_set = set(paths)
    changed_tests = [p for p in paths if _is_test_path(p)]
    findings: List[Finding] = []

    # 规则 1：execution_plane/ 非测试文件必须带 tests/ 变更或提交说明豁免。
    ep_non_test = [
        p for p in paths if EXECUTION_PLANE_NON_TEST_RE.match(p) and not _is_test_path(p)
    ]
    if ep_non_test:
        if not changed_tests and not EXEMPTION_RE.search(message or ""):
            findings.append(
                Finding(
                    rule="execution_plane_requires_tests_or_exemption",
                    path=", ".join(ep_non_test),
                    message=(
                        "改动 execution_plane/ 下非测试文件但同 diff 无 tests/ 变更，"
                        "也未在提交说明声明豁免（IMPACT_EXEMPT: <原因>）。"
                    ),
                    expected_tests=["tests/test_*.py"],
                )
            )

    # 规则 2：敏感共享/引擎文件必须命中对应引擎或 parity 测试清单。
    for label, path_re, test_patterns in SENSITIVE_TEST_RULES:
        compiled_tests = [re.compile(pat) for pat in test_patterns]
        for rel in paths:
            if not re.match(path_re, rel):
                continue
            hit = any(any(pat.search(test_path) for pat in compiled_tests) for test_path in changed_tests)
            if not hit:
                findings.append(
                    Finding(
                        rule="sensitive_file_requires_engine_or_parity_tests",
                        path=rel,
                        message=(
                            f"改动敏感文件 {rel}（{label}）但同 diff 未命中对应引擎/parity 测试清单；"
                            "请补充/运行对应测试或说明豁免。"
                        ),
                        expected_tests=list(test_patterns),
                    )
                )
    return findings


def run_check(
    *,
    changed_paths: Optional[Sequence[str]] = None,
    message: Optional[str] = None,
    message_file: Optional[str] = None,
    root: Path = ROOT,
) -> tuple[List[str], List[Finding]]:
    paths = (
        sorted({_norm_path(p) for p in changed_paths if _norm_path(p)})
        if changed_paths is not None
        else collect_changed_files(root)
    )
    msg = collect_commit_message(root, explicit=message, message_file=message_file)
    return paths, evaluate_impact(paths, msg)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_impact_matrix.py",
        description="影响面矩阵检查（默认只告警 exit 0；--strict 时告警 exit 1）。",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="存在告警时返回 exit 1（默认只告警 exit 0）",
    )
    parser.add_argument(
        "--changed-files",
        action="append",
        default=[],
        help="覆盖 git diff 的变更文件列表（可重复或逗号分隔；仅供测试/离线使用）",
    )
    parser.add_argument("--message", default=None, help="用于豁免声明的提交说明文本")
    parser.add_argument("--message-file", default=None, help="从文件读取提交说明文本")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    parser.add_argument("--quiet", "-q", action="store_true", help="仅输出告警/摘要")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    changed: Optional[List[str]] = None
    if args.changed_files:
        changed = []
        for raw in args.changed_files:
            changed.extend(part.strip() for part in str(raw).split(",") if part.strip())
    paths, findings = run_check(
        changed_paths=changed,
        message=args.message,
        message_file=args.message_file,
    )
    payload = {
        "changed_files": paths,
        "findings": [f.as_dict() for f in findings],
        "warnings": len(findings),
        "strict": bool(args.strict),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not args.quiet:
        print(f"[impact-matrix] changed files: {len(paths)}")
        if not findings:
            print("[impact-matrix] OK: 未发现影响面矩阵告警。")
        else:
            for finding in findings:
                print(f"[impact-matrix][WARN] {finding.rule}: {finding.message}")
                if finding.expected_tests:
                    print(
                        "[impact-matrix]   expected tests: "
                        + ", ".join(finding.expected_tests)
                    )
            print(f"[impact-matrix] warnings={len(findings)} (soft mode)" if not args.strict
                  else f"[impact-matrix] warnings={len(findings)} (strict mode)")
    else:
        for finding in findings:
            print(f"[impact-matrix][WARN] {finding.path}: {finding.message}")
    if args.strict and findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

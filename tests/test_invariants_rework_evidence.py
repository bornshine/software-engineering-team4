"""Item 44/45 Wave 0 返工收敛 / 证据历史护栏（e/f/g）。

历史基线违反已由轨道 B/C 在本波修复，原先的 ``expectedFailure`` 标记已摘除，
现为常驻回归断言：
e) 总合流打回路径必须写入 ``failure_fingerprints``
   （Item44 B-02、Item45 INV-6/R4；轨道 B 本波修复）；
f) execution_plane 返工反馈构造必须带「已通过约束」段
   （Item44 B-01、Item45 INV-5/R4；轨道 B 本波修复）；
g) QA-FINAL 报告与构建/冒烟日志不得覆盖历史
   （Item45 INV-7/R6、T-11；轨道 C 本波修复）。
"""

from __future__ import annotations

import ast
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


def _calls_and_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            names.add(sub.attr)
    return names


class ReworkAndEvidenceInvariantTests(unittest.TestCase):
    def test_total_reject_path_writes_failure_fingerprints(self) -> None:
        """e) 总合流打回（total_reject）分支必须记录 failure_fingerprints。

        历史违反：Item44 B-02 / Item45 INV-6 —— ``execution_plane/_service_review.py``
        的 ``_rework_action`` 中 ``total_reject`` 分支曾不写 ``failure_fingerprints``；
        现状：轨道 B 已在本波修复。
        """
        src = _read("execution_plane/_service_review.py")
        tree = ast.parse(src)
        target = None
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            has_total_reject = any(
                isinstance(sub, ast.Constant) and sub.value == "total_reject"
                for sub in ast.walk(node)
            )
            if has_total_reject:
                if target is None or (node.end_lineno - node.lineno) < (
                    target.end_lineno - target.lineno
                ):
                    target = node
        self.assertIsNotNone(target, "找不到处理 total_reject 的函数")
        fn_src = ast.get_source_segment(src, target) or ""
        names = _calls_and_names(target)
        fingerprint_tokens = {
            "failure_fingerprints",
            "failure_fingerprint",
            "record_failure",
            "append_failure",
            "record_round",
            "append_round",
            "convergence_gate",
        }
        direct = bool(names & fingerprint_tokens) or "failure_fingerprints" in fn_src

        # 一跳调用图：目标函数调用的其他函数/方法若写 failure_fingerprints 也算命中。
        helper_names: set[str] = set()
        for path in sorted((ROOT / "execution_plane").glob("*.py")) + sorted(
            (ROOT / "se_contracts").glob("*ledger*.py")
        ):
            try:
                helper_tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            helper_src = path.read_text(encoding="utf-8", errors="replace")
            for hnode in ast.walk(helper_tree):
                if isinstance(hnode, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    "failure_fingerprints" in (ast.get_source_segment(helper_src, hnode) or "")
                ):
                    helper_names.add(hnode.name)
        via_helper = bool(names & helper_names)
        self.assertTrue(
            direct or via_helper,
            "total_reject 分支未写入 failure_fingerprints（也不调用写入指纹的助手函数）；"
            f"目标函数={target.name}，调用名={sorted(names)[:30]}",
        )

    def test_rework_feedback_has_passed_constraints_section(self) -> None:
        """f) 返工反馈构造必须包含「已通过约束」段（+ 本轮新失败段）。

        历史违反：Item44 B-01 / Item45 INV-5 —— 此前
        ``_service_produce._compose_previous_feedback`` 只有当前反馈/上一版 FAIL/
        单条 last_total_rejection，没有历史已通过约束账本；现状：轨道 B 已在本波修复。
        """
        passed_re = re.compile(
            r"(已通过约束|历史已修约束|已通过.{0,6}约束|已修.{0,6}严禁回归|严禁回归|历史已修)"
        )
        prod_src = _read("execution_plane/_service_produce.py")
        prod_tree = ast.parse(prod_src)
        compose = next(
            (
                n
                for n in ast.walk(prod_tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name == "_compose_previous_feedback"
            ),
            None,
        )
        self.assertIsNotNone(compose, "找不到 _compose_previous_feedback")
        compose_src = ast.get_source_segment(prod_src, compose) or ""
        compose_names = _calls_and_names(compose)
        # 同文件内被 compose 调用的本地助手函数文本（一跳）。
        local_helper_texts = []
        for node in ast.walk(prod_tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in compose_names
                and node is not compose
            ):
                local_helper_texts.append(ast.get_source_segment(prod_src, node) or "")
        scope_texts = [compose_src, *local_helper_texts]

        # 账本若已下沉共享模块（轨道 B 新增 se_contracts/rework_ledger.py）也纳入。
        ledger_files = sorted((ROOT / "se_contracts").glob("*ledger*.py"))
        ledger_texts: list[tuple[Path, str]] = []
        for path in ledger_files:
            text = path.read_text(encoding="utf-8", errors="replace")
            ledger_texts.append((path, text))
            if path.stem in prod_src or path.name in prod_src:
                scope_texts.append(text)
        # 也允许把段常量定义在 execution_plane 其他同构返工模块中并被导入。
        for path in sorted((ROOT / "execution_plane").glob("*.py")):
            if path.name == "_service_produce.py":
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if passed_re.search(text) and path.stem in prod_src:
                scope_texts.append(text)

        combined = "\n".join(scope_texts)
        self.assertTrue(
            passed_re.search(combined),
            "返工反馈构造缺少「已通过约束」段标记（Item44 B-01）；"
            f"ledger files={[p.name for p, _ in ledger_texts]}",
        )

    def test_qa_final_report_and_build_logs_preserve_history(self) -> None:
        """g) QA-FINAL 报告与构建日志不得覆盖历史。

        历史违反：Item45 INV-7/R6/T-11 —— ``_merger_qa_final.py`` 曾单值覆盖
        ``qa_final_report`` 且 ``integration_workspace.py`` 日志名恒 ``attempt1``；
        现状：轨道 C 已在本波修复。
        """
        # 1) 构建/冒烟日志行为：同 stage/target/attempt 连续两次执行，两次输出都必须保留。
        from se_contracts.integration_workspace import WorkspaceManager

        with tempfile.TemporaryDirectory(prefix="inv_log_hist_") as tmp:
            root = Path(tmp)
            manager = WorkspaceManager(root / "ws", root / "state")
            target = root / "target"
            target.mkdir(parents=True, exist_ok=True)
            session = SimpleNamespace(
                project_id="proj-log-history",
                spec_version="v1.0.0",
                tech_profile=SimpleNamespace(
                    runtime_harness={"build": "node build.js", "smoke": "node test.js"}
                ),
            )
            marker = {"text": "run-one-marker"}

            def _fake_run(cmd, cwd, timeout, env=None):
                return subprocess.CompletedProcess(cmd, 0, marker["text"] + "\n", "")

            with patch(
                "se_contracts.integration_workspace.run_configured_command",
                side_effect=_fake_run,
            ):
                ok1, _rec1, log1 = manager.run_build_and_smoke(
                    session,
                    target_dir=target,
                    stage="QA_FINAL_REPORT",
                    target_id="QA-FINAL",
                    attempt=1,
                    is_mock_mode=True,
                    force_run=True,
                )
                marker["text"] = "run-two-marker"
                ok2, _rec2, log2 = manager.run_build_and_smoke(
                    session,
                    target_dir=target,
                    stage="QA_FINAL_REPORT",
                    target_id="QA-FINAL",
                    attempt=1,
                    is_mock_mode=True,
                    force_run=True,
                )
            self.assertTrue(ok1 and ok2)
            self.assertTrue(log1 and log2)
            log_files = [
                p
                for p in (root / "state").rglob("*")
                if p.is_file() and ("log" in p.name.lower() or p.suffix == ".log")
            ]
            self.assertTrue(log_files, "未发现构建/冒烟日志文件")
            combined = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in log_files)
            self.assertIn("run-one-marker", combined, "首轮构建/冒烟日志被覆盖丢失")
            self.assertIn("run-two-marker", combined, "次轮构建/冒烟日志未保留")
            self.assertTrue(log1 and log2, f"日志路径为空: log1={log1}, log2={log2}")

        # 2) QA-FINAL 报告历史机制：持久化层必须出现追加/历史表/归档入口，而非单值覆盖。
        merger_src = _read("execution_plane/_merger_qa_final.py")
        history_re = re.compile(
            r"(qa_final_report_history|total_qa_final_reports|qa_final_reports\b"
            r"|append_qa_final|record_qa_final_report|save_qa_final_report"
            r"|archive_qa_final|qa_final_history|report_history|history_report"
            r"|append_\w*report|record_\w*report|save_\w*report|archive_\w*report)",
            re.IGNORECASE,
        )
        matches = history_re.findall(merger_src)
        self.assertTrue(
            matches,
            "QA-FINAL 报告仍只有单值覆盖（_merger_qa_final.py 未出现历史追加/归档入口）；"
            "Item45 INV-7 要求 append-only 报告历史",
        )


if __name__ == "__main__":
    unittest.main()

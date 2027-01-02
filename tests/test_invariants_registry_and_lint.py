"""Item 44/45 Wave 0 防漂移护栏：注册表、AST 魔数扫描、重复实现、前端缓存、可发现性。

本套件全部基于当前基线（HEAD=892459e）可运行：
- 已知违反点显式登记在白名单中（注释注明 Item44/45 编号与预计移除波次/轨道）；
- 新增违反点会立即红灯；
- 白名单中已被后续修复消除的条目允许保留（清理时再删），不反向报错。

覆盖：
b) AST 扫描 execution_plane/ orchestrator/ se_contracts/ studio/ 下裸 ``[:N]`` 与
   ``limit=N``（N>=300）的截断/反馈/摘录点：基线白名单 + 新增即失败；
c) 不允许出现第二份同名 ``run_l2_group_reviews`` / ``filter_compile_warnings_for_task``
   类实现（现状违反点进白名单）；
h) error_catalog 每个错误码必须有人话文案（复用 tests/test_error_catalog.py，不重复）；
i) studio_frontend/index.html 与 frontend/*.html 引用的 JS ``?v=`` 版本号与文件存在/可解析；
j) tests/test_item44_*.py 可被 unittest（tests.<module>）发现。
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import unittest
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

ROOT = Path(__file__).resolve().parents[1]

TRUNCATION_SCAN_ROOTS = ("execution_plane", "orchestrator", "se_contracts", "studio")
#: 注册表本体不参与裸截断扫描（它是唯一允许集中登记上限数字的地方）。
AST_SCAN_EXCLUDED = frozenset({"se_contracts/limits.py"})
AST_LIMIT_KEYWORDS = frozenset({"limit", "max_chars", "max_total_chars", "max_chars_per_file"})
AST_MIN_LIMIT = 300
SKIP_DIR_PARTS = frozenset({"__pycache__", "node_modules", ".pytest_cache", ".git"})

#: 基线白名单：HEAD=892459e 已存在的裸截断/限长点（key -> 出现次数）。
#: 修复/迁移调用点后应把对应条目移除；新增点必须先登记到 se_contracts/limits.py
#: 并用 clip_head_tail / get_limit 表达，不允许继续写裸数字。
BASELINE_AST_TRUNCATION_WHITELIST: Dict[str, int] = {
    "execution_plane/_merger_qa_final.py::_TotalMergerQaFinalMixin._backfill_release_receipts::slice::2000::str(getattr(outcome, 'failure', '') or '')": 1,
    'execution_plane/_merger_qa_final.py::_TotalMergerQaFinalMixin._backfill_release_receipts::slice::6000::failure_text': 1,
    'execution_plane/_merger_qa_final.py::_TotalMergerQaFinalMixin._backfill_release_receipts::slice::600::text': 1,
    "execution_plane/_merger_qa_final.py::_TotalMergerQaFinalMixin._run_qa_final_locked::slice::300::str(getattr(r, 'detail', ''))": 1,
    'execution_plane/_merger_qa_final.py::_TotalMergerQaFinalMixin._run_qa_final_locked::slice::4000::str(release_gate_error)': 1,
    "execution_plane/_merger_qa_final.py::_TotalMergerQaFinalMixin._run_qa_final_locked::slice::500::str(getattr(r, 'evidence', ''))": 1,
    "execution_plane/_merger_qa_final.py::_TotalMergerQaFinalMixin._run_qa_final_locked::slice::6000::str([(r.check_id, r.result, str(getattr(r, 'detail', ''))[:300], str(getattr(r, 'evidence', ''))[:500]) for r in failed])": 1,
    'execution_plane/_service_helpers.py::_check_audit_summary::slice::400::detail': 1,
    'execution_plane/_service_helpers.py::run_level1_checks_guarded::slice::500::str(exc)': 1,
    'execution_plane/_service_produce.py::_ServiceProduceMixin._produce::limit::2000::_svc().artifact_preview::limit': 1,
    'execution_plane/_service_produce.py::_ServiceProduceMixin._record_ai_failure::slice::1000::message': 3,
    'execution_plane/_service_produce.py::_ServiceProduceMixin._record_ai_failure::slice::300::message': 2,
    'execution_plane/_service_produce.py::_ServiceProduceMixin._record_ai_failure::slice::600::message': 1,
    'execution_plane/_service_produce.py::_collect_style_anchor_reference::slice::1200::idx_text': 1,
    'execution_plane/_service_produce.py::_collect_style_anchor_reference::slice::700::content': 1,
    'execution_plane/_service_produce.py::_extract_total_rejection_feedback::limit::2000::_clip_feedback_text::limit': 1,
    'execution_plane/_service_produce.py::_extract_total_rejection_feedback::limit::400::_clip_feedback_text::limit': 1,
    'execution_plane/_service_produce.py::_extract_total_rejection_feedback::limit::700::_clip_feedback_text::limit': 2,
    'execution_plane/_service_produce.py::_extract_total_rejection_feedback::slice::2000::bs_detail': 1,
    "execution_plane/_service_remote.py::_ServiceRemoteMixin.reject_protocol_event::slice::500::str(reason or '')": 1,
    "execution_plane/_service_review.py::_ServiceReviewMixin.park_retry_exhausted_item::slice::2000::str(reason or '').strip()": 1,
    "execution_plane/_service_state.py::_ServiceStateMixin._lightweight_integration_projection::slice::1200::str(fail.get('detail') or '')": 1,
    "execution_plane/_service_state.py::_ServiceStateMixin._lightweight_integration_projection::slice::1200::str(parsed.get('detail') or '')": 1,
    "execution_plane/_service_state.py::_ServiceStateMixin._snapshot::slice::6000::f['text']": 1,
    'execution_plane/_service_state.py::_ServiceStateMixin.emit_status_report::slice::2000::note': 1,
    "execution_plane/_service_total.py::_ServiceTotalMixin._total_rework_proposal::slice::4096::(failure.get('detail') or code or '总合流验证未通过').strip()": 1,
    'execution_plane/_service_total.py::_ServiceTotalMixin._total_rework_proposal::slice::512::evidence': 1,
    'execution_plane/ai.py::Calls._call_api::slice::500::safe_detail': 1,
    'execution_plane/ai.py::Calls._call_api::slice::500::self.guard.redact_text(err_text)': 1,
    'execution_plane/ai.py::Calls._call_api::slice::500::self.guard.redact_text(outcome.error_message)': 1,
    'execution_plane/ai.py::Calls._error_entry::slice::500::self.guard.redact_text(message)': 1,
    'execution_plane/ai.py::ExecutionAiRunner.run_prepared::slice::300::str(exc)': 2,
    "execution_plane/ai.py::apply_repair_patch::slice::500::str(result.get('reason') or '')": 1,
    'execution_plane/ai.py::materialize::slice::400::json.dumps(result, ensure_ascii=False, default=str)': 1,
    'execution_plane/ai.py::materialize::slice::400::repr(result)': 1,
    'execution_plane/godot_release_entry.py::_check_script_errors::slice::300::detail': 1,
    'execution_plane/release_evidence.py::_deny::slice::800::str(evidence)': 1,
    'execution_plane/repair.py::repair_failure_check::slice::400::last_detail': 1,
    'execution_plane/repair.py::repair_failure_check::slice::500::last_detail': 1,
    'execution_plane/rework.py::_normalize_failure_text::slice::400::text': 1,
    "execution_plane/server.py::ExecutionRequestHandler._live_status._compact_error_text::slice::1000::' — '.join(parts)": 1,
    'execution_plane/server.py::ExecutionRequestHandler._live_status._compact_error_text::slice::1000::json.dumps(val, ensure_ascii=False)': 1,
    'execution_plane/server.py::ExecutionRequestHandler._live_status._compact_error_text::slice::1000::str(val)': 2,
    "execution_plane/server.py::ExecutionRequestHandler._live_status::slice::1200::str(fail.get('detail') or '')": 1,
    'execution_plane/server.py::ExecutionRequestHandler._live_status::slice::300::str(x)': 1,
    'execution_plane/server.py::ExecutionRequestHandler._live_status::slice::600::str(l2_summary_val)': 1,
    'execution_plane/server.py::StandaloneExecutionRuntime._autorun_group_impl._capture_error::slice::300::message': 1,
    "execution_plane/server.py::StandaloneExecutionRuntime._autorun_group_impl._maybe_auto_rework_total::slice::1600::resolved_plan['reason']": 1,
    'execution_plane/server.py::StandaloneExecutionRuntime._autorun_group_impl::slice::400::rework_reason': 1,
    'execution_plane/server.py::StandaloneExecutionRuntime._force_rework_group_items::slice::2000::reason': 1,
    'execution_plane/server.py::StandaloneExecutionRuntime._force_rework_group_items::slice::500::reason': 2,
    "execution_plane/server.py::StandaloneExecutionRuntime._reset_group_autorun_retries::slice::2000::str(reason or '').strip()": 1,
    "execution_plane/server.py::_format_rework_failure_reason::slice::1900::f'人工触发自动返工重修：{text}'": 1,
    'execution_plane/service.py::ExecutionService.ai_settings::slice::500::change_reason': 1,
    'execution_plane/service.py::ExecutionService.execute_command::slice::300::self.guard.redact_text(str(exc))': 1,
    'execution_plane/total_verify.py::run_l2_group_reviews::slice::1000::message': 1,
    'execution_plane/total_verify.py::run_l2_group_reviews::slice::300::message': 1,
    'orchestrator/_engine_dispatch.py::_EngineDispatchMixin._dispatch_ready_groups_locked.send_pending::slice::1000::str(last_exc)': 1,
    'orchestrator/_engine_dispatch.py::_EngineDispatchMixin._reject_incoming_message::slice::500::reason': 1,
    'orchestrator/_engine_reception.py::_EngineReceptionMixin._finalize_rework_convergence_stop::slice::300::self.guard.redact_text(str(exc))': 1,
    "orchestrator/_engine_reception.py::_EngineReceptionMixin.receive_e8_package::slice::1000::str(failure.get('detail') or '')": 1,
    'orchestrator/architecture_planner.py::plan_architecture::slice::4000::content': 3,
    'orchestrator/e8_receiver.py::run_l2_group_reviews::slice::1000::message': 1,
    'orchestrator/e8_receiver.py::run_l2_group_reviews::slice::300::message': 1,
    'orchestrator/execution_channel.py::HttpExecutionChannel.poll_incoming::slice::500::self.rejected_messages': 1,
    "se_contracts/context.py::pack_task_context::slice::800::h.summary or ''": 1,
    "se_contracts/contract_checks.py::apply_contract_strength::slice::300::str(getattr(finding, 'evidence', ''))": 2,
    "se_contracts/contract_checks.py::apply_contract_strength::slice::500::str(getattr(finding, 'evidence', ''))": 1,
    "se_contracts/contract_checks.py::evaluate_contract_items::slice::500::'; '.join((str(e) for e in errors))": 1,
    "se_contracts/contract_checks.py::evaluate_contract_items::slice::500::str(record.get('detail') or record.get('evidence') or f'{check_id} -> {result}')": 1,
    "se_contracts/deliverable_specs.py::_is_mock_marked_workdir::slice::512::fp.read_text(encoding='utf-8', errors='replace')": 1,
    'se_contracts/integration_workspace.py::WorkspaceManager.run_build_and_smoke::limit::4000::_format_smoke_failure_summary::limit': 1,
    "se_contracts/integration_workspace.py::WorkspaceManager.run_build_and_smoke::slice::400::' | '.join(script_err_lines[:4])": 1,
    'se_contracts/level2_qa.py::_apply_grounding_review::slice::300::reason_summary': 2,
    'se_contracts/level2_qa.py::_apply_grounding_review::slice::400::reason_summary': 1,
    'se_contracts/level2_qa.py::_apply_grounding_review::slice::600::reason_summary': 1,
    "se_contracts/level2_qa.py::_apply_l2_contract_gate::slice::1200::json.dumps({'gate_version': gate.get('gate_version'), 'required_keys': required_keys, 'checks': checks, 'deterministic_facts': deterministic_facts, 'qa_self_rep": 1,
    "se_contracts/level2_qa.py::_apply_l2_contract_gate::slice::1400::'；'.join(deterministic)": 1,
    "se_contracts/level2_qa.py::_apply_l2_contract_gate::slice::800::str(evidence_text or '').strip()": 1,
    'se_contracts/level2_qa.py::_apply_l2_contract_gate::slice::900::json.dumps(deterministic, ensure_ascii=False)': 1,
    'se_contracts/level2_qa.py::_apply_l2_contract_gate::slice::900::json.dumps(problems, ensure_ascii=False)': 1,
    'se_contracts/level2_qa.py::_merge_sharded_reports::slice::1500::notes': 1,
    "se_contracts/level2_qa.py::run_level2_qa::slice::4000::data['choices'][0]['message']['content']": 1,
    'se_contracts/release_plan.py::build_acceptance_basis::slice::300::str(check_config_error)': 1,
    "se_contracts/scenario_runner.py::_is_managed_file::slice::512::path.read_text(encoding='utf-8', errors='ignore')": 1,
    'se_contracts/scenario_runner.py::_refresh_if_managed_js_harness::slice::512::existing_text': 1,
    'se_contracts/scenario_runner.py::_run_via_external_harness::limit::600::_format_smoke_failure_summary::limit': 1,
    'se_contracts/scenario_runner.py::run_scenarios_replay_with_evidence::slice::4000::run_log': 1,
    'se_contracts/scenario_runner.py::run_seam_scenarios_replay::limit::600::_format_smoke_failure_summary::limit': 1,
    "studio/server.py::StudioRequestHandler._handle_apply_model_library::slice::400::f'{type(exc).__name__}: {exc}'": 1,
    'studio/server.py::StudioRequestHandler._handle_apply_model_library::slice::600::err_msg': 1,
    "studio/server.py::StudioRequestHandler._handle_failover_model_pool::slice::500::raw.decode('utf-8', errors='replace')": 1,
    "studio/server.py::StudioRequestHandler._load_handoff_in_execution_detailed::slice::300::raw_body.decode('utf-8', errors='replace').strip()": 1,
    "studio/server.py::StudioRequestHandler._load_handoff_in_execution_detailed::slice::400::f'{type(exc).__name__}: {exc}'": 2,
    "studio/server.py::StudioRequestHandler._sync_default_execution_roster_over_http::slice::300::raw.decode('utf-8', errors='replace').strip()": 1,
    "studio/server.py::StudioRequestHandler._sync_default_execution_roster_over_http::slice::400::f'{type(exc).__name__}: {exc}'": 1,
    "studio/server.py::StudioRequestHandler._sync_execution_ai_over_http::slice::300::post_raw.decode('utf-8', errors='replace').strip()": 1,
    "studio/server.py::StudioRequestHandler._sync_execution_ai_over_http::slice::300::raw.decode('utf-8', errors='replace').strip()": 1,
    "studio/server.py::StudioRequestHandler._sync_execution_ai_over_http::slice::400::f'expand roster failed: {type(exc).__name__}: {exc}'": 1,
    "studio/server.py::StudioRequestHandler._sync_execution_ai_over_http::slice::400::f'{type(exc).__name__}: {exc}'": 1,
    'studio/server.py::StudioRequestHandler._sync_pool_to_l2_and_l3::slice::400::err': 2,
    "studio/server.py::StudioRequestHandler._sync_pool_to_l2_and_l3::slice::400::f'{type(exc).__name__}: {exc}'": 3,
}

# 基线刷新说明（Wave 0 合流时以集成工作区现状重新生成）：
# HEAD=892459e 原基线为 103 项/118 处；Wave 1 并行轨道新增 3 处（2 项 + 1 处重复）
# 已在 Item44 最终合流中全部迁移到 se_contracts/limits.py 命名常量并从白名单移除：
#   - server.py rework_reason[:2000]（2 处）→ limits.GROUP_REVIEW_REASON_CHARS
#   - level2_qa.py 两处 200000 文件读 → limits.L2_QA_RUNTIME_ENTRY_READ_CHARS

#: 已知重复实现白名单（file, def name）：
#: - orchestrator/e8_receiver.py::run_l2_group_reviews 与
#:   execution_plane/total_verify.py::run_l2_group_reviews 为 Item44 F-03 /
#:   Item45 INV-3 / R1 的平行实现，预计 Wave 2 下沉共享模块后删除/收敛；
#: - execution_plane/_service_produce.py::_filter_compile_warnings_for_task 为
#:   Item39/Item45 INV-3 的 L3 重复拷贝（与 se_contracts/context.py 共享实现漂移），
#:   预计 Wave 2 删除并改调共享函数。
BASELINE_DUPLICATE_DEFS: Dict[Tuple[str, str], int] = {
    ("orchestrator/e8_receiver.py", "run_l2_group_reviews"): 1,
    ("execution_plane/total_verify.py", "run_l2_group_reviews"): 1,
    ("se_contracts/context.py", "filter_compile_warnings_for_task"): 1,
    ("execution_plane/_service_produce.py", "_filter_compile_warnings_for_task"): 1,
}
DUPLICATE_FAMILIES: Dict[str, str] = {
    "run_l2_group_reviews": "run_l2_group_reviews",
    "filter_compile_warnings_for_task": "filter_compile_warnings_for_task",
    "_filter_compile_warnings_for_task": "filter_compile_warnings_for_task",
}


def _enclosing_qualname(node: ast.AST, parents: Dict[ast.AST, ast.AST]) -> str:
    names: List[str] = []
    cur: ast.AST | None = node
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(cur.name)
        cur = parents.get(cur)
    return ".".join(reversed(names)) or "<module>"


def _scan_truncation_sources(sources: Dict[str, str]) -> Counter:
    """Return Counter of truncation sites keyed by stable path/func/expr identifiers."""
    found: Counter = Counter()
    for rel in sorted(sources):
        if rel in AST_SCAN_EXCLUDED:
            continue
        text = sources[rel]
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            raise AssertionError(f"无法解析待扫描源码 {rel}: {exc}") from exc
        parents: Dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        for node in ast.walk(tree):
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
                sl = node.slice
                lower_ok = sl.lower is None or (
                    isinstance(sl.lower, ast.Constant) and sl.lower.value in (0, None)
                )
                upper = sl.upper
                if (
                    lower_ok
                    and isinstance(upper, ast.Constant)
                    and isinstance(upper.value, int)
                    and not isinstance(upper.value, bool)
                    and upper.value >= AST_MIN_LIMIT
                ):
                    expr = re.sub(r"\s+", " ", ast.unparse(node.value))[:160]
                    key = (
                        f"{rel}::{_enclosing_qualname(node, parents)}"
                        f"::slice::{upper.value}::{expr}"
                    )
                    found[key] += 1
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if (
                        kw.arg in AST_LIMIT_KEYWORDS
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, int)
                        and not isinstance(kw.value.value, bool)
                        and kw.value.value >= AST_MIN_LIMIT
                    ):
                        func = re.sub(r"\s+", " ", ast.unparse(node.func))[:120]
                        key = (
                            f"{rel}::{_enclosing_qualname(node, parents)}"
                            f"::limit::{kw.value.value}::{func}::{kw.arg}"
                        )
                        found[key] += 1
    return found


def _worktree_py_sources(root: Path = ROOT) -> Dict[str, str]:
    sources: Dict[str, str] = {}
    for rel_root in TRUNCATION_SCAN_ROOTS:
        base = root / rel_root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if any(part in SKIP_DIR_PARTS for part in path.parts):
                continue
            rel = path.relative_to(root).as_posix()
            if rel in AST_SCAN_EXCLUDED:
                continue
            sources[rel] = path.read_text(encoding="utf-8", errors="replace")
    return sources


def _scan_definitions(sources: Dict[str, str], names: Iterable[str]) -> List[Tuple[str, str]]:
    wanted = set(names)
    defs: List[Tuple[str, str]] = []
    for rel in sorted(sources):
        try:
            tree = ast.parse(sources[rel])
        except SyntaxError as exc:
            raise AssertionError(f"无法解析 {rel}: {exc}") from exc
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
                defs.append((rel, node.name))
    return defs


class LimitsRegistryTests(unittest.TestCase):
    def test_limits_registry_values_and_clip_head_tail(self) -> None:
        from se_contracts import limits

        self.assertGreaterEqual(len(limits.LIMITS), 40)
        for name, value in limits.LIMITS.items():
            self.assertIsInstance(value, int, name)
            self.assertGreater(value, 0, name)
            self.assertEqual(getattr(limits, name), value, f"常量与注册表不一致: {name}")
            self.assertEqual(limits.get_limit(name), value)
        self.assertEqual(limits.get_limit("FEEDBACK_TOTAL_REJECTION_CHARS"), 8000)
        self.assertEqual(limits.get_limit("SMOKE_FAILURE_DETAIL_CHARS"), 4000)
        self.assertEqual(limits.get_limit("L2_QA_KEY_ENTRY_EXCERPT_CHARS"), 64000)
        self.assertEqual(limits.get_limit("INTEG_REF_PER_FILE_CHARS"), 64000)
        self.assertEqual(limits.get_limit("REPAIR_PATCH_TOTAL_CHARS"), 140000)
        self.assertEqual(limits.get_limit("L2_QA_RUNTIME_ENTRY_READ_CHARS"), 200000)
        self.assertEqual(limits.get_limit("MAX_BROWSER_CASE_STEPS"), 32)
        self.assertEqual(limits.get_limit("MAX_BROWSER_STEP_REPEAT"), 64)
        self.assertEqual(limits.get_limit("MAX_BROWSER_STEP_WAIT_MS"), 5000)
        self.assertEqual(limits.maybe_limit("NO_SUCH_LIMIT", 123), 123)
        self.assertIsNone(limits.maybe_limit("NO_SUCH_LIMIT"))
        with self.assertRaises(KeyError):
            limits.get_limit("NO_SUCH_LIMIT")

        # clip_head_tail: 短文本原样返回；超限保留头尾 + 标记且总长 <= limit。
        short = "x" * 100
        self.assertEqual(limits.clip_head_tail(short, 300), short)
        text = "HEAD-MARK" + ("m" * 2000) + "-TAIL-MARK"
        clipped = limits.clip_head_tail(text, 300, "…MID…")
        self.assertLessEqual(len(clipped), 300)
        self.assertTrue(clipped.startswith("HEAD-MARK"))
        self.assertTrue(clipped.endswith("-TAIL-MARK"))
        self.assertIn("…MID…", clipped)
        # head_ratio=1/3 保留更多尾部（错误断言尾）。
        clipped_tail = limits.clip_head_tail(text, 300, "…", head_ratio=1.0 / 3.0)
        self.assertLessEqual(len(clipped_tail), 300)
        self.assertTrue(clipped_tail.endswith("-TAIL-MARK"))
        self.assertLess(clipped_tail.index("…"), clipped.index("…"))
        # 边界与异常输入。
        self.assertEqual(limits.clip_head_tail(None, 300), "")
        self.assertEqual(limits.clip_head_tail("abcdef", 0), "")
        self.assertEqual(limits.clip_head_tail("abcdef", 2, "…"), "…f")
        self.assertEqual(limits.clip_head_tail("abcdef", 1, "…"), "…")
        self.assertEqual(
            limits.clip_to_flow(text, "FEEDBACK_DEFAULT_CHARS"),
            limits.clip_head_tail(text, 600),
        )
        self.assertEqual(
            limits.clip_to_flow(text, "SMOKE_FAILURE_DETAIL_CHARS"),
            limits.clip_head_tail(text, 4000),
        )

    def test_no_new_bare_truncation_sites(self) -> None:
        """b) 裸 ``[:N]`` / ``limit=N`` (N>=300) 只允许基线白名单内的已知点。"""
        actual = _scan_truncation_sources(_worktree_py_sources())
        baseline = Counter(BASELINE_AST_TRUNCATION_WHITELIST)
        new_sites = actual - baseline
        if new_sites:
            detail = "\n".join(
                f"  + x{count} {key}" for key, count in sorted(new_sites.items())
            )
            self.fail(
                "发现新增的裸截断/限长魔数（N>=300）；请先登记到 se_contracts/limits.py "
                "并使用 get_limit()/clip_head_tail()，不要新增裸数字：\n" + detail
            )

    def test_no_new_duplicate_cross_layer_implementations(self) -> None:
        """c) 不允许新增同名的 run_l2_group_reviews / filter_compile_warnings 类实现。"""
        sources = _worktree_py_sources()
        defs = _scan_definitions(sources, DUPLICATE_FAMILIES.keys())
        actual = Counter(defs)
        baseline = Counter(BASELINE_DUPLICATE_DEFS)
        new_defs = actual - baseline
        total = sum(actual.values())
        # 收敛到唯一一份共享实现后（total==1）允许出现在新位置，无需先改白名单。
        if new_defs and total > 1:
            detail = "\n".join(
                f"  + x{count} {rel}::{name}" for (rel, name), count in sorted(new_defs.items())
            )
            known = "\n".join(
                f"  - {rel}::{name} (已知，待 Wave 2 收敛)" for rel, name in sorted(baseline)
            )
            self.fail(
                "发现平行的同名跨层实现；同一契约只允许一份共享实现"
                "（Item44 F-03 / Item45 INV-3）：\n" + detail + "\n当前已知白名单：\n" + known
            )

    def test_frontend_js_cache_versions_exist_and_parse(self) -> None:
        """i) studio_frontend/index.html 与 frontend/*.html 的 JS ?v= 文件存在且可解析。"""
        html_files = [ROOT / "studio_frontend" / "index.html", *sorted((ROOT / "frontend").glob("*.html"))]
        script_re = re.compile(
            r"""<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""",
            re.IGNORECASE,
        )
        checked: Dict[Path, str] = {}
        for html in html_files:
            self.assertTrue(html.is_file(), f"缺少前端入口页: {html}")
            content = html.read_text(encoding="utf-8", errors="replace")
            refs = script_re.findall(content)
            self.assertTrue(refs, f"{html.name} 未引用任何脚本")
            for ref in refs:
                if re.match(r"^(?:[a-z]+:)?//", ref, re.IGNORECASE) or ref.startswith("data:"):
                    continue
                path_part, _, query = ref.partition("?")
                version_match = re.search(r"(?:^|&)v=([^&]+)", query)
                self.assertIsNotNone(
                    version_match, f"{html.relative_to(ROOT)} 的脚本 {ref} 缺少 ?v= 缓存版本"
                )
                self.assertTrue(
                    (version_match.group(1) or "").strip(),
                    f"{html.relative_to(ROOT)} 的脚本 {ref} 的 ?v= 为空",
                )
                js_path = (html.parent / path_part).resolve()
                self.assertTrue(
                    js_path.is_file(),
                    f"{html.relative_to(ROOT)} 引用的脚本不存在: {path_part}",
                )
                checked[js_path] = ref
        self.assertTrue(checked, "未找到任何本地 JS 引用")

        node = shutil.which("node.exe") or shutil.which("node")
        if not node:
            return
        for js_path in sorted(checked):
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"JS 语法检查失败 {js_path.relative_to(ROOT)}: {proc.stderr or proc.stdout}",
            )

    def test_item44_tests_discoverable_by_unittest(self) -> None:
        """j) tests/test_item44_*.py 均可被 unittest.TestLoader 按 tests.<module> 发现。"""
        files = sorted((ROOT / "tests").glob("test_item44_*.py"))
        loader = unittest.TestLoader()
        loaded_names: List[str] = []
        failed: List[str] = []
        for path in files:
            self.assertRegex(
                path.name,
                r"^test_[A-Za-z0-9_]+\.py$",
                f"item44 测试文件名不合法（unittest 无法发现）: {path.name}",
            )
            mod_name = f"tests.{path.stem}"
            suite = loader.loadTestsFromName(mod_name)
            stack = [suite]
            count = 0
            while stack:
                item = stack.pop()
                if isinstance(item, unittest.TestSuite):
                    stack.extend(list(item))
                elif type(item).__name__ == "_FailedTest":
                    failed.append(f"{mod_name}: {item}")
                else:
                    count += 1
            loaded_names.append(f"{mod_name}(tests={count})")
        self.assertEqual(failed, [], "以下 tests/test_item44_*.py 无法被 unittest 导入/发现：\n" + "\n".join(failed))

    def test_error_catalog_has_human_text_reusing_existing_suite(self) -> None:
        """h) 复用既有 tests/test_error_catalog.py 断言（不重复实现校验逻辑）。"""
        from tests.test_error_catalog import ErrorCatalogTests

        for method_name in (
            "test_every_backend_error_code_has_catalog_entry",
            "test_catalog_entries_have_human_fields",
        ):
            case = ErrorCatalogTests(method_name)
            result = unittest.TestResult()
            case.run(result)
            self.assertEqual(
                (result.failures, result.errors),
                ([], []),
                f"既有 error_catalog 检查 {method_name} 失败: {result.failures + result.errors}",
            )


#: Item 45 Batch 5 永久防回流门禁：核心运行时源码与启动器不得再出现单项目
#: （西游/开门）专有标识符、状态/事件名或题材词。``se_drive`` 是平台 Godot
#: real-entry/v1 通用契约 API，不是单项目硬编码，故不列入禁用词。
CORE_RUNTIME_ROOTS = (
    "se_contracts",
    "execution_plane",
    "orchestrator",
    "engine_plugins",
    "plugins",
    "deliberation",
)
CORE_RUNTIME_ENTRY_FILES = (
    "run_all.py",
    "app.py",
    "deliberation_app.py",
    "execution_app.py",
    "studio_app.py",
)
CORE_RUNTIME_SUFFIXES = frozenset({".py", ".mjs", ".gd"})
CORE_RUNTIME_HARDCODE_TOKENS = (
    "EVT_DRINK_RIVER_WATER",
    "IN_CONCEAL_DISGUISE",
    "IN_SPRING_SAMPLE_SAMPLE",
    "IN_SUBMIT_EVIDENCE_SUBMIT",
    "IN_ADVANCE_PHASE_SWITCH_PHASE",
    "ST_WATER_CURSE_STAGE",
    "ST_COURT_SUSPICION",
    "EVT_BREAK_CURSE",
    "EVT_DEBATE_EXPOSED",
    "EVT_DOOR_OPENED",
    "EVT_RHYTHM_PENALTY",
    "door_progress",
    "door_resistance",
    "LEGACY_XIYOU",
    "legacy_xiyou",
    "落胎泉",
    "子母河",
    "破咒",
    "疑心",
    "隐瞒",
    "真品试样",
    "西游",
    "女儿国",
    "开门",
    "curse_system",
    "court_system",
    "hasBreakInFrame",
    "finalBranchReached",
    "xiyou",
)

#: Batch 5 已清零：核心运行时与启动器不允许任何白名单豁免。
BATCH5_PENDING_HARDCODE_WHITELIST: Dict[str, Tuple[str, ...]] = {}

#: Batch 5 删除的 14 个 orchestrator 历史 re-export shim 与死桥接脚本，禁止回流。
DELETED_COMPAT_SHIMS = (
    "orchestrator/budget_guard.py",
    "orchestrator/check_registry.py",
    "orchestrator/context_packer.py",
    "orchestrator/deliverable_audit.py",
    "orchestrator/git_sandbox.py",
    "orchestrator/handoff_loader.py",
    "orchestrator/harness_bootstrap.py",
    "orchestrator/schemas.py",
    "orchestrator/state_owner.py",
    "orchestrator/tech_bootstrap.py",
    "orchestrator/workspace_manager.py",
    "orchestrator/verifier/level1.py",
    "orchestrator/verifier/level2_qa.py",
    "orchestrator/verifier/scenario_runner.py",
)
DELETED_BRIDGE_SCRIPTS = ("plugins/engines/godot4-2d/mcp_bridge.py",)


def _scan_core_runtime_hardcodes(root: Path = ROOT) -> Dict[str, List[Tuple[str, int, str]]]:
    """Return {rel_path: [(token, line_no, line_text), ...]} for banned tokens."""
    hits: Dict[str, List[Tuple[str, int, str]]] = {}
    lowered_tokens = [(tok, tok.lower()) for tok in CORE_RUNTIME_HARDCODE_TOKENS]
    candidates: List[Path] = []
    for rel_root in CORE_RUNTIME_ROOTS:
        base = root / rel_root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in CORE_RUNTIME_SUFFIXES:
                continue
            if any(part in SKIP_DIR_PARTS for part in path.parts):
                continue
            candidates.append(path)
    for rel_file in CORE_RUNTIME_ENTRY_FILES:
        entry = root / rel_file
        if entry.is_file():
            candidates.append(entry)
    for path in sorted(set(candidates)):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        lowered = text.lower()
        file_hits: List[Tuple[str, int, str]] = []
        for token, low_token in lowered_tokens:
            if low_token in lowered:
                for idx, line in enumerate(text.splitlines(), start=1):
                    if low_token in line.lower():
                        file_hits.append((token, idx, line.strip()))
        if file_hits:
            hits[rel] = file_hits
    return hits


class CoreRuntimeZeroSingleProjectHardcodeInvariantTests(unittest.TestCase):
    def test_core_runtime_zero_single_project_xiyou_hardcodes(self) -> None:
        """Item 45 Batch 5: 核心运行时源码与启动器零单项目（西游/开门）硬编码。"""
        # Batch 5 已清零，白名单必须为空。
        self.assertEqual(BATCH5_PENDING_HARDCODE_WHITELIST, {})
        for rel, allowed_tokens in BATCH5_PENDING_HARDCODE_WHITELIST.items():
            self.assertTrue((ROOT / rel).is_file(), f"白名单文件不存在: {rel}")
            self.assertTrue(allowed_tokens, f"空白名单必须移除: {rel}")

        hits = _scan_core_runtime_hardcodes()
        unexpected: Dict[str, List[Tuple[str, int, str]]] = {}
        for rel, file_hits in hits.items():
            allowed = set(BATCH5_PENDING_HARDCODE_WHITELIST.get(rel, ()))
            bad = [
                (tok, line_no, line_text)
                for tok, line_no, line_text in file_hits
                if tok.lower() not in {a.lower() for a in allowed}
            ]
            if bad:
                unexpected[rel] = bad
        if unexpected:
            detail = "\n".join(
                f"  {rel}: " + "; ".join(
                    f"L{line_no} {tok} -> {line_text[:120]}"
                    for tok, line_no, line_text in bad[:6]
                )
                for rel, bad in sorted(unexpected.items())
            )
            self.fail(
                "核心运行时源码出现单项目（西游/开门）专有硬编码；请删除项目特判并"
                "迁移到契约驱动/测试侧夹具（se_contracts|execution_plane|orchestrator|"
                "engine_plugins|plugins|deliberation|启动器）：\n" + detail
            )

    def test_removed_compat_shims_and_mcp_bridge_do_not_return(self) -> None:
        """Item 45 Batch 5: 14 个 orchestrator shim 与 mcp_bridge.py 不得回流。"""
        offenders = [
            rel for rel in (*DELETED_COMPAT_SHIMS, *DELETED_BRIDGE_SCRIPTS)
            if (ROOT / rel).exists()
        ]
        self.assertEqual(
            offenders,
            [],
            "已删除的历史兼容 shim/死桥接脚本回流: " + "、".join(offenders),
        )


if __name__ == "__main__":
    unittest.main()

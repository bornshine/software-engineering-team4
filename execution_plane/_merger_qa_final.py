"""QA-FINAL, audit backfill, release hard gate, and total acceptance mixin for TotalMerger."""

from __future__ import annotations

import contextvars
import copy
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, List, Optional, Tuple

from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import (
    ERR_TOTAL_DIRTY_PACKAGES,
    ERR_TOTAL_MOCK_NOT_RELEASABLE,
    ERR_TOTAL_NOT_COMPLETE,
    ERR_TOTAL_QA_FINAL_NOT_PASSED,
    ERR_TOTAL_STATE_CONFLICT,
    ERR_WORKTREE_CREATE,
    EVENT_QA_FINAL_COMPLETED,
    EVENT_TOTAL_ACCEPTED,
    EVENT_TOTAL_REJECTED,
    TOTAL_EVENT_SOURCE,
    TOTAL_MANIFEST_FILENAME,
    FinalDelivery,
    IntegrationError,
    IntegrationSnapshot,
    PackageReceiptIndexEntry,
    QaFinalReport,
    TotalIntegrationState,
    TotalPackageStatus,
    candidate_ref_for,
    release_tag_for,
)
from se_contracts.schemas import ArtifactManifest, HandoffBundle, Level2Report, SessionState, TaskKind
from se_contracts.seam_governance import (
    ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
    ERR_SEAM_REWORK_LIMIT_REACHED,
)
from se_contracts.write_scope import get_scenario_dir

from ._merger_helpers import (
    QA_VERDICT_NO_VERDICT,
    _coerce_bundle,
    _coerce_session,
    _tm,
    _validate_id,
)
from .release_evidence import RELEASE_ENTRY_ENGINES
from .total_adapter import is_delegated

logger = logging.getLogger("execution_plane.total_merger")

_QA_FINAL_PROGRESS_CB: contextvars.ContextVar[Optional[Callable[[Dict[str, Any]], None]]] = (
    contextvars.ContextVar("qa_final_progress_cb", default=None)
)


def set_qa_final_progress_callback(
    cb: Optional[Callable[[Dict[str, Any]], None]],
) -> contextvars.Token:
    """Bind a per-execution-context progress callback for ``run_qa_final``."""
    return _QA_FINAL_PROGRESS_CB.set(cb)


def reset_qa_final_progress_callback(token: contextvars.Token) -> None:
    """Restore the previous ``run_qa_final`` progress callback."""
    _QA_FINAL_PROGRESS_CB.reset(token)


# ---------------------------------------------------------------------------
# INV-7：QA-FINAL 报告 append-only 证据历史
# ---------------------------------------------------------------------------
# 旧列 total_integration.qa_final_report 继续写最新一份（保持既有 UI/API 不变），
# 同时每轮完整报告追加到独立的 total_qa_final_history 表；旧库首次访问自动建表，
# 并回填旧列当前遗留的最新报告（如 proj-de635b 的历史末轮）。
QA_FINAL_HISTORY_TABLE = "total_qa_final_history"
_QA_FINAL_HISTORY_LIMIT_DEFAULT = 50
_QA_FINAL_HISTORY_LIMIT_MAX = 200
_QA_FINAL_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS total_qa_final_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    spec_version TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    rework_generation INTEGER NOT NULL DEFAULT 0,
    head_commit TEXT,
    head_tree TEXT,
    report_sha256 TEXT NOT NULL,
    verdict TEXT,
    passed INTEGER NOT NULL DEFAULT 0,
    report TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_total_qa_final_history_project
    ON total_qa_final_history (project_id, spec_version, round_no);
"""


def _history_db_path(store_or_db: Any) -> Optional[Path]:
    db_path = getattr(store_or_db, "db_path", None)
    if db_path is None and isinstance(store_or_db, (str, Path)):
        db_path = store_or_db
    return Path(db_path) if db_path else None


def _ensure_qa_final_history_table(conn: sqlite3.Connection) -> None:
    conn.executescript(_QA_FINAL_HISTORY_SCHEMA)


def _decode_history_report(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _insert_qa_final_history_row(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    spec_version: str,
    round_no: int,
    report_data: Dict[str, Any],
    created_at: str,
) -> None:
    report_json = json.dumps(report_data, ensure_ascii=False, sort_keys=True)
    report_sha = stable_json_sha256(report_data)
    verdict = str(report_data.get("verdict") or "")
    if not verdict:
        verdict = "PASS" if report_data.get("passed") else (
            "NO_VERDICT" if report_data.get("blocking_reasons") and
            any("no_verdict" in str(x) for x in report_data.get("blocking_reasons") or [])
            else "REJECT"
        )
    conn.execute(
        f"INSERT INTO {QA_FINAL_HISTORY_TABLE}"
        " (project_id, spec_version, round_no, rework_generation, head_commit,"
        " head_tree, report_sha256, verdict, passed, report, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            project_id,
            spec_version,
            int(round_no),
            int(report_data.get("rework_generation") or 0),
            report_data.get("head_commit"),
            report_data.get("head_tree"),
            report_sha,
            verdict,
            1 if report_data.get("passed") else 0,
            report_json,
            created_at or _tm().utc_now_iso(),
        ),
    )


def _backfill_latest_qa_final_history(
    conn: sqlite3.Connection, project_id: str, spec_version: str
) -> int:
    """旧库迁移：历史表为空且 total_integration 已有最新报告时补录一条。"""
    existing = conn.execute(
        f"SELECT COUNT(*) FROM {QA_FINAL_HISTORY_TABLE} WHERE project_id=? AND spec_version=?",
        (project_id, spec_version),
    ).fetchone()[0]
    if existing:
        return 0
    try:
        row = conn.execute(
            "SELECT qa_final_report, updated_at FROM total_integration"
            " WHERE project_id=? AND spec_version=?",
            (project_id, spec_version),
        ).fetchone()
    except sqlite3.Error:
        return 0
    if row is None:
        return 0
    old_report = _decode_history_report(row[0])
    if not old_report:
        return 0
    _insert_qa_final_history_row(
        conn,
        project_id=project_id,
        spec_version=spec_version,
        round_no=1,
        report_data=old_report,
        created_at=str(old_report.get("verified_at") or row[1] or _tm().utc_now_iso()),
    )
    return 1


def record_qa_final_history(
    store_or_db: Any,
    project_id: str,
    spec_version: str,
    report_data: Dict[str, Any],
    *,
    created_at: Optional[str] = None,
) -> Dict[str, Any]:
    """追加一轮 QA-FINAL 完整报告到不可变历史表（并确保旧库自动建表/回填）。"""
    _validate_id(project_id, "project_id")
    _validate_id(spec_version, "spec_version")
    db_path = _history_db_path(store_or_db)
    if db_path is None:
        raise ValueError("total merger store 缺少 db_path，无法记录 QA-FINAL 历史。")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        _ensure_qa_final_history_table(conn)
        _backfill_latest_qa_final_history(conn, project_id, spec_version)
        current_max = conn.execute(
            f"SELECT COALESCE(MAX(round_no), 0) FROM {QA_FINAL_HISTORY_TABLE}"
            " WHERE project_id=? AND spec_version=?",
            (project_id, spec_version),
        ).fetchone()[0]
        round_no = int(current_max or 0) + 1
        stamp = created_at or _tm().utc_now_iso()
        _insert_qa_final_history_row(
            conn,
            project_id=project_id,
            spec_version=spec_version,
            round_no=round_no,
            report_data=report_data,
            created_at=stamp,
        )
        conn.commit()
        return {
            "round": round_no,
            "report_sha256": stable_json_sha256(report_data),
            "verdict": str(report_data.get("verdict") or ""),
            "created_at": stamp,
        }
    finally:
        conn.close()


def read_qa_final_history(
    store_or_db: Any,
    project_id: str,
    spec_version: str,
    *,
    limit: int = _QA_FINAL_HISTORY_LIMIT_DEFAULT,
    include_report: bool = True,
) -> List[Dict[str, Any]]:
    """受控读取 QA-FINAL 证据历史（按轮次升序，最近 limit 条；缺表自动建/回填）。"""
    _validate_id(project_id, "project_id")
    _validate_id(spec_version, "spec_version")
    try:
        limit_int = int(limit)
    except (TypeError, ValueError):
        limit_int = _QA_FINAL_HISTORY_LIMIT_DEFAULT
    limit_int = max(0, min(limit_int, _QA_FINAL_HISTORY_LIMIT_MAX))
    if limit_int == 0:
        return []
    db_path = _history_db_path(store_or_db)
    if db_path is None or not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            _ensure_qa_final_history_table(conn)
            _backfill_latest_qa_final_history(conn, project_id, spec_version)
            conn.commit()
        except sqlite3.Error:
            # 只读库兜底：表不存在时返回空历史，不阻断读取。
            conn.rollback()
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (QA_FINAL_HISTORY_TABLE,),
            ).fetchone()
            if not has_table:
                return []
        rows = conn.execute(
            f"SELECT round_no, report_sha256, verdict, passed, rework_generation,"
            f" head_commit, head_tree, report, created_at FROM {QA_FINAL_HISTORY_TABLE}"
            " WHERE project_id=? AND spec_version=?"
            " ORDER BY round_no DESC, id DESC LIMIT ?",
            (project_id, spec_version, limit_int),
        ).fetchall()
    finally:
        conn.close()
    out: List[Dict[str, Any]] = []
    for row in reversed(rows):
        entry: Dict[str, Any] = {
            "round": int(row["round_no"]),
            "round_no": int(row["round_no"]),
            "report_sha256": str(row["report_sha256"] or ""),
            "verdict": str(row["verdict"] or ""),
            "passed": bool(row["passed"]),
            "rework_generation": int(row["rework_generation"] or 0),
            "head_commit": row["head_commit"],
            "head_tree": row["head_tree"],
            "created_at": str(row["created_at"] or ""),
        }
        if include_report:
            entry["report"] = _decode_history_report(row["report"])
        out.append(entry)
    return out


class _TotalMergerQaFinalMixin:
    """Audit backfill, optional withdrawal, release hard gate, QA-FINAL, and total acceptance."""

    def _record_qa_final_history(
        self, project_id: str, spec_version: str, report_data: Dict[str, Any]
    ) -> None:
        store = getattr(self, "store", None)
        if store is None or getattr(store, "db_path", None) is None:
            return
        record_qa_final_history(store, project_id, spec_version, report_data)

    def qa_final_history(
        self,
        project_id: str,
        spec_version: str,
        *,
        limit: int = _QA_FINAL_HISTORY_LIMIT_DEFAULT,
        include_report: bool = True,
    ) -> List[Dict[str, Any]]:
        """受控读取项目 QA-FINAL 多轮完整报告历史（append-only，旧轮次不被覆盖）。"""
        return read_qa_final_history(
            getattr(self, "store", None),
            project_id,
            spec_version,
            limit=limit,
            include_report=include_report,
        )

    def _emit_qa_final_progress(
        self,
        event: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        cb = progress_cb or _QA_FINAL_PROGRESS_CB.get() or getattr(self, "_qa_final_progress_cb", None)
        if not callable(cb):
            return
        try:
            cb(dict(event))
        except Exception as exc:
            logger.debug("qa_final progress callback ignored error: %s", exc)

    def _release_withdrawals(self, project_id, spec_version):
        return [event["payload"] for event in self.store.list_events(
            project_id, spec_version, event_type="total_optional_withdrawal", limit=None)]

    @staticmethod
    def _allows_legacy_unbound_backfill(contract: Any) -> bool:
        """Whether ``contract`` allows audited reverification backfill for legacy unbound real packages."""
        if contract is None:
            return False
        for attr in ("allow_auto_backfill", "allow_legacy_backfill", "allow_legacy_unbound_backfill"):
            if getattr(contract, attr, None) is False:
                return False
        for attr in ("forbid_auto_backfill", "disable_auto_backfill", "forbid_legacy_backfill"):
            if getattr(contract, attr, None) is True:
                return False
        return True

    @staticmethod
    def _is_solo_only_package(row: Dict[str, Any]) -> bool:
        original = row.get("receipt") or {}
        entry = ((row.get("payload") or {}).get("group_entry") or {})
        return bool(
            original.get("solo_only") is True
            or original.get("verification_scope") == "solo_only"
            or original.get("synthetic_context") is True
            or entry.get("solo_only") is True
        )

    def _collect_legacy_unbound_backfill(
        self,
        contract: Any,
        on_main: List[str],
        packages: List[Dict[str, Any]],
    ) -> Dict[str, str]:
        """Scan active real MERGED packages whose release_receipt has release_binding=None.

        Only packages that were genuinely merged in real mode with a valid candidate
        receipt and NEVER bound to any ReleaseContract (``release_binding is None``)
        qualify for audited reverification backfill. Packages already bound to a
        different/older contract (``release_binding is not None``), mock packages,
        solo_only packages, or packages with missing/tampered receipts are strictly
        excluded so the release gate rejects them.
        """
        if not self._allows_legacy_unbound_backfill(contract):
            return {}
        approved_groups = set(contract.required_groups + contract.optional_groups)
        latest = self._latest_by_group(packages)
        by_commit = {
            row.get("candidate_commit"): row
            for row in packages
            if row.get("candidate_commit")
        }
        auto_backfill: Dict[str, str] = {}
        for commit in on_main[1:]:
            row = by_commit.get(commit)
            if row is None or row.get("status") != TotalPackageStatus.MERGED.value:
                continue
            gid = row.get("group_id")
            if gid not in approved_groups:
                continue
            active = latest.get(gid)
            if not active or active.get("package_sha256") != row.get("package_sha256"):
                continue
            if not row.get("candidate_tree") or not row.get("integration_base"):
                continue
            original = row.get("receipt")
            if not isinstance(original, dict) or original.get("verification_mode") != "real":
                continue
            if self._is_solo_only_package(row):
                continue
            independent = original.get("release_receipt")
            if not isinstance(independent, dict) or not independent:
                continue
            # Strictly require release_binding is None (never auto-overwrite a
            # package already bound to another/mismatched contract).
            if independent.get("release_binding") is not None:
                continue
            expected_sha = stable_json_sha256(
                {k: v for k, v in independent.items() if k != "receipt_sha256"}
            )
            if independent.get("receipt_sha256") != expected_sha:
                continue
            auto_backfill[commit] = f"AUTO-LEGACY-UNBOUND:{gid}:{commit[:12]}"
        return auto_backfill

    def _has_legacy_unbound_candidates(self, contract: Any, packages: List[Dict[str, Any]]) -> bool:
        if not self._allows_legacy_unbound_backfill(contract):
            return False
        approved_groups = set(contract.required_groups + contract.optional_groups)
        for row in self._latest_by_group(packages).values():
            if row.get("status") != TotalPackageStatus.MERGED.value:
                continue
            if row.get("group_id") not in approved_groups or not row.get("candidate_commit"):
                continue
            original = row.get("receipt")
            if not isinstance(original, dict) or original.get("verification_mode") != "real":
                continue
            if self._is_solo_only_package(row):
                continue
            independent = original.get("release_receipt")
            if isinstance(independent, dict) and independent and independent.get("release_binding") is None:
                return True
        return False

    def _auto_legacy_binding_rows(
        self, contract: Any, packages: List[Dict[str, Any]]
    ) -> List[Tuple[Dict[str, Any], str]]:
        """MERGED real packages whose release_binding only drifted by a frozen
        auto-derived ``html_cases`` profile (never human/operator contracts)."""
        if str(getattr(contract, "contract_source", "") or "").strip() != (
            "auto_derived_from_approved_plan"
        ):
            return []
        profile_getter = getattr(contract, "auto_legacy_binding_profile", None)
        if not callable(profile_getter):
            return []
        approved_groups = set(contract.required_groups + contract.optional_groups)
        out: List[Tuple[Dict[str, Any], str]] = []
        for row in self._latest_by_group(packages).values():
            if row.get("status") != TotalPackageStatus.MERGED.value:
                continue
            gid = str(row.get("group_id") or "")
            if gid not in approved_groups or not row.get("candidate_commit"):
                continue
            original = row.get("receipt")
            if not isinstance(original, dict) or original.get("verification_mode") != "real":
                continue
            if self._is_solo_only_package(row):
                continue
            independent = original.get("release_receipt")
            if not isinstance(independent, dict) or not independent:
                continue
            profile = profile_getter(independent.get("release_binding"))
            if profile:
                out.append((row, str(profile)))
        return out

    def _has_auto_legacy_binding_candidates(
        self, contract: Any, packages: List[Dict[str, Any]]
    ) -> bool:
        return bool(self._auto_legacy_binding_rows(contract, packages))

    def _auto_legacy_rebind_profile(
        self,
        project_id: str,
        spec_version: str,
        row: Dict[str, Any],
        contract: Any,
        plan: Optional[Dict[str, Any]],
        acceptance: Dict[str, Any],
    ) -> Optional[str]:
        """Validate every preserved substantive/evidence/authorization invariant
        before allowing a deterministic (LLM-free) binding rebind.

        Returns the legacy profile name when eligible; ``None`` means leave the
        receipt untouched (``release_gate`` will still reject it with its own
        exact reason).
        """
        gid = str(row.get("group_id") or "")
        original = row.get("receipt") or {}
        independent = original.get("release_receipt") or {}
        if not isinstance(independent, dict) or not independent:
            return None
        profile = contract.auto_legacy_binding_profile(independent.get("release_binding"))
        if not profile:
            return None
        # 1) Original receipt internal digest must be intact.
        checked = {k: v for k, v in independent.items() if k != "receipt_sha256"}
        if independent.get("receipt_sha256") != stable_json_sha256(checked):
            return None
        # 2) Acceptance basis must still match the current approved basis.
        acceptance_sha = acceptance.get("acceptance_basis_sha256") if acceptance else None
        if not acceptance_sha or (
            independent.get("acceptance_basis_sha256") != acceptance_sha
        ):
            return None
        # 3) L1/L2 pass evidence and task_evidence_sha256 must be preserved.
        published = ((plan or {}).get("published_plan") or {}) if isinstance(plan, dict) else {}
        group_spec = (published.get("groups") or {}).get(gid) or {}
        task_ids = [str(t) for t in (group_spec.get("task_ids") or [])]
        if not task_ids:
            return None
        l1 = original.get("l1_reports") or {}
        l2 = original.get("l2_reports") or {}
        task_sha = stable_json_sha256({"l1": l1, "l2": l2})
        if independent.get("task_evidence_sha256") != task_sha:
            return None
        for tid in task_ids:
            if (l1.get(tid) or {}).get("passed") is not True:
                return None
            if (l2.get(tid) or {}).get("decision") != "PASS":
                return None
        # 4) Authorization chain must remain valid (native dispatch manifest or
        #    audit-backfill original authorization), exactly as release_gate.
        payload = row.get("payload") or {}
        group_entry = payload.get("group_entry") or {}
        origin = independent.get("origin")
        if origin == "audit_backfill":
            authorization = original.get("backfill_original_authorization") or {}
            if not authorization or independent.get("authorization") != authorization:
                return None
        else:
            authorization = group_entry.get("release_authorization") or {}
            if not authorization or independent.get("authorization") != authorization:
                return None
            manifest = ((((plan or {}).get("dispatched") or {}).get(gid) or {}).get("manifest") or {})
            if (
                not manifest.get("authorization_id")
                or authorization.get("authorization_id") != manifest.get("authorization_id")
                or authorization.get("manifest_sha256") != stable_json_sha256(manifest)
            ):
                return None
        # 5) Delegated (v6) merge audit receipt must validate unchanged.
        v6 = group_entry.get("v6") or {}
        if is_delegated(v6):
            audit_receipt = original.get("merge_audit_receipt") or {}
            try:
                audit = _tm().validate_merge_audit_receipt(
                    audit_receipt,
                    original.get("verification_evidence"),
                    group_id=gid,
                    authorization_id=v6.get("authorization_id"),
                    revision_seq=v6.get("revision_seq"),
                    task_ids=v6.get("task_ids"),
                    candidate_id=row.get("candidate_id"),
                    manifest_sha256=v6.get("artifact_manifest_sha256"),
                    target_branch=(v6.get("delegation") or {}).get("target_branch"),
                )
            except Exception:
                return None
            drift_compat = (
                origin == "audit_backfill"
                and _tm()._delegated_evidence_ref_drift_only(
                    audit.get("errors"), audit_receipt, original.get("verification_evidence")
                )
            )
            if (
                (not audit.get("valid") and not drift_compat)
                or audit_receipt.get("git_commit_sha") != row.get("candidate_commit")
                or audit_receipt.get("git_tree_sha") != row.get("candidate_tree")
            ):
                return None
        return str(profile)

    def _rebind_auto_legacy_receipts(
        self,
        project_id: str,
        spec_version: str,
        contract: Any,
        plan: Optional[Dict[str, Any]],
        packages: List[Dict[str, Any]],
        *,
        skip_commits: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        """Deterministically rebind historical auto-contract receipts whose only
        drift is the frozen auto-derived ``html_cases`` version.

        No LLM/producer reverification is invoked; the original receipt's
        L1/L2/task_evidence/authorization/merge-audit evidence is preserved and
        re-validated, and an auditable event + embedded compat record is stored.
        """
        acceptance = self._acceptance_evidence(project_id, spec_version) or {}
        rebound: List[Dict[str, Any]] = []
        for row, _profile in self._auto_legacy_binding_rows(contract, packages):
            commit = row.get("candidate_commit")
            if skip_commits and commit in skip_commits:
                continue
            profile = self._auto_legacy_rebind_profile(
                project_id, spec_version, row, contract, plan, acceptance
            )
            if not profile:
                continue
            gid = str(row.get("group_id") or "")
            original = row.get("receipt") or {}
            independent = original.get("release_receipt") or {}
            old_binding = copy.deepcopy(independent.get("release_binding") or {})
            old_receipt_sha = independent.get("receipt_sha256")
            new_binding = contract.identity
            compat = {
                "schema_version": "auto-contract-binding-compat/v1",
                "reason": "auto_derived_html_cases_version_drift",
                "legacy_html_cases_profile": profile,
                "from_contract_sha256": old_binding.get("contract_sha256"),
                "to_contract_sha256": new_binding.get("contract_sha256"),
                "from_approval_id": old_binding.get("approval_id"),
                "to_approval_id": new_binding.get("approval_id"),
                "contract_source": getattr(contract, "contract_source", ""),
                "original_receipt_sha256": old_receipt_sha,
                "validation": (
                    "deterministic_preserved_l1_l2_task_evidence_authorization"
                ),
            }
            proof = copy.deepcopy(independent)
            proof["release_binding"] = new_binding
            proof["auto_contract_compat"] = compat
            proof.pop("receipt_sha256", None)
            proof["receipt_sha256"] = stable_json_sha256(proof)
            updated_receipt = {
                **original,
                "release_receipt": proof,
                "auto_contract_compat": compat,
                "auto_contract_compat_previous_receipt_sha256": old_receipt_sha,
            }
            updated_row = self.store.update_package(
                project_id, spec_version, gid, row["package_sha256"],
                receipt=updated_receipt,
            )
            old_sha = str(old_binding.get("contract_sha256") or "")
            new_sha = str(new_binding.get("contract_sha256") or "")
            self._emit(
                project_id, spec_version, "total_auto_contract_receipt_rebound",
                {
                    "group_id": gid,
                    "package_sha256": row["package_sha256"],
                    "candidate_commit": commit,
                    **compat,
                    "previous_receipt_sha256": old_receipt_sha,
                    "new_receipt_sha256": proof["receipt_sha256"],
                    "audit_id": f"auto-compat-{gid}-{old_sha[:12]}-{new_sha[:12]}",
                },
            )
            rebound.append(updated_row)
        if rebound:
            by_commit = {r.get("candidate_commit"): r for r in rebound}
            packages = [by_commit.get(item.get("candidate_commit"), item) for item in packages]
        return packages

    def _backfill_release_receipts(
        self, project_id, spec_version, contract, session, bundle, config, *, progress_cb=None
    ):
        plan = self.release_plan_provider(project_id, spec_version)
        revisions = {item["from_plan_sha256"]: item["change_id"]
                     for item in (plan or {}).get("acceptance_revisions", [])}
        packages = self.store.list_packages(project_id, spec_version)
        auto_legacy_candidates = self._auto_legacy_binding_rows(contract, packages)
        if (not contract.audit_backfill and not revisions
                and not self._has_legacy_unbound_candidates(contract, packages)
                and not auto_legacy_candidates):
            return
        if auto_legacy_candidates:
            # Explicit operator/CCR backfill targets keep their full LLM
            # reverification path; deterministic compat only handles receipts
            # with no explicit backfill/CCR audit id.
            skip_commits = set()
            for row, _profile in auto_legacy_candidates:
                commit = row.get("candidate_commit")
                if commit in contract.audit_backfill:
                    skip_commits.add(commit)
                    continue
                entry = ((row.get("payload") or {}).get("group_entry") or {})
                grant_graph = (entry.get("release_authorization") or {}).get("graph_sha256")
                if grant_graph in contract.superseded_plan_sha256s and revisions.get(grant_graph):
                    skip_commits.add(commit)
            packages = self._rebind_auto_legacy_receipts(
                project_id, spec_version, contract, plan, packages,
                skip_commits=skip_commits,
            )
            # No remaining explicit/legacy-unbound work after deterministic
            # rebinding -> stop before any LLM/producer reverification.
            if (not contract.audit_backfill and not revisions
                    and not self._has_legacy_unbound_candidates(contract, packages)):
                return
        git = self._git(project_id, spec_version)
        head = _tm().clean_head(git)
        acceptance = self._acceptance_evidence(project_id, spec_version) or {}
        on_main = _tm().run_git(git, ["rev-list", "--first-parent", "--reverse", head]).splitlines()
        by_commit = {row.get("candidate_commit"): row for row in packages}
        if set(contract.audit_backfill) - set(on_main[1:]):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "审批的回填提交不在当前合流履历。",
                                   {"reason": "backfill_candidate_unverifiable"})
        legacy_unbound_backfill = self._collect_legacy_unbound_backfill(contract, on_main, packages)
        pending_targets: List[Tuple[str, str]] = []
        for _commit in on_main[1:]:
            _row = by_commit.get(_commit)
            _entry = ((_row or {}).get("payload") or {}).get("group_entry") or {}
            _grant_graph = (_entry.get("release_authorization") or {}).get("graph_sha256")
            _change_id = revisions.get(_grant_graph) if _grant_graph in contract.superseded_plan_sha256s else None
            _audit_id = (
                contract.audit_backfill.get(_commit)
                or (f"CCR-{_change_id}" if _change_id else None)
                or legacy_unbound_backfill.get(_commit)
            )
            if not _audit_id:
                continue
            _orig = (_row.get("receipt") or {}) if isinstance(_row, dict) else {}
            _ind = _orig.get("release_receipt") or {}
            if (isinstance(_row, dict) and _row.get("status") in {"MERGED", "SUPERSEDED"}
                    and contract.binding_matches_current(_ind.get("release_binding"))
                    and _ind.get("acceptance_basis_sha256") == acceptance.get("acceptance_basis_sha256")
                    and _ind.get("task_evidence_sha256")):
                continue
            pending_targets.append((_commit, str((_row or {}).get("group_id") or "")))
        total_backfill = len(pending_targets)
        backfill_index = 0
        if total_backfill > 0:
            self._emit_qa_final_progress(
                {
                    "stage": "backfill",
                    "status": "running",
                    "current": 0,
                    "total": total_backfill,
                    "group_id": "",
                    "label": f"正在复验回填历史合流包 (0/{total_backfill})",
                },
                progress_cb=progress_cb,
            )
        for commit in on_main[1:]:
            row = by_commit.get(commit)
            entry = ((row or {}).get("payload") or {}).get("group_entry") or {}
            grant_graph = (entry.get("release_authorization") or {}).get("graph_sha256")
            change_id = revisions.get(grant_graph) if grant_graph in contract.superseded_plan_sha256s else None
            explicit_audit_id = contract.audit_backfill.get(commit)
            ccr_audit_id = f"CCR-{change_id}" if change_id else None
            legacy_audit_id = legacy_unbound_backfill.get(commit)
            audit_id = explicit_audit_id or ccr_audit_id or legacy_audit_id
            if not audit_id:
                continue
            is_legacy_unbound = bool(not explicit_audit_id and not ccr_audit_id and legacy_audit_id)
            if row is None or row["status"] not in {"MERGED", "SUPERSEDED"}:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "审计回填找不到原合流候选。",
                                       {"reason": "backfill_candidate_unverifiable", "candidate_commit": commit})
            original = row.get("receipt") or {}
            independent = original.get("release_receipt") or {}
            if (contract.binding_matches_current(independent.get("release_binding"))
                    and independent.get("acceptance_basis_sha256") == acceptance.get("acceptance_basis_sha256")
                    and independent.get("task_evidence_sha256")):
                continue
            if is_legacy_unbound and (
                independent.get("release_binding") is not None
                or original.get("verification_mode") != "real"
                or self._is_solo_only_package(row)
            ):
                raise IntegrationError(
                    ERR_TOTAL_QA_FINAL_NOT_PASSED,
                    "历史未绑定包不符合自动受审计复验条件。",
                    {"reason": "legacy_unbound_backfill_ineligible", "candidate_commit": commit,
                     "group_id": row["group_id"]},
                )
            gid = row["group_id"]
            if total_backfill > 0:
                backfill_index += 1
                self._emit_qa_final_progress(
                    {
                        "stage": "backfill",
                        "status": "running",
                        "current": backfill_index,
                        "total": total_backfill,
                        "group_id": gid,
                        "label": f"正在复验回填历史合流包 ({backfill_index}/{total_backfill}: {gid})",
                    },
                    progress_cb=progress_cb,
                )
            group_entry, artifacts, original_session, original_bundle, synthetic, _ = self._package_context(
                project_id, spec_version, row)
            current_manifest = (((plan or {}).get("dispatched") or {}).get(gid) or {}).get("manifest") or {}
            authorization = group_entry.get("release_authorization")
            if not authorization:
                v6 = group_entry.get("v6") or {}
                delegated = original.get("merge_audit_receipt") or {}
                audit = _tm().validate_merge_audit_receipt(
                    delegated, original.get("verification_evidence"), group_id=gid,
                    authorization_id=current_manifest.get("authorization_id"),
                    revision_seq=current_manifest.get("revision_seq"), task_ids=v6.get("task_ids"),
                    candidate_id=row.get("candidate_id"), manifest_sha256=stable_json_sha256(current_manifest),
                    target_branch=(v6.get("delegation") or {}).get("target_branch"),
                )
                if (current_manifest.get("authorization_id") and audit["valid"]
                        and delegated.get("git_commit_sha") == commit
                        and delegated.get("git_tree_sha") == row["candidate_tree"]):
                    authorization = {
                        "authorization_id": current_manifest["authorization_id"],
                        "revision_seq": current_manifest.get("revision_seq"),
                        "graph_sha256": current_manifest.get("graph_sha256"),
                        "manifest_sha256": stable_json_sha256(current_manifest),
                    }
            # 原授权核验两条等价路径：
            # 1) 组未重派单：原授权 manifest 与当前派单 manifest 摘要一致；
            # 2) 组已重派单（计划迁移后新 authorization/revision/graph）：
            #    当前 manifest 必然与原授权不同，改按合流当时留下的证据链
            #    核验原授权——graph 须在运营契约承认的 superseded 链内
            #    （与 build_candidate_receipt 同一口径）、任务范围与当前
            #    published_plan 逐项一致、v6 上下文与原授权一致，且在场的
            #    委托合流回执/原生发布回执须全部按原授权校验通过（至少
            #    一件在场）。任一在场证据校验失败即不可核验，不跳过。
            matches_current = bool(
                current_manifest and authorization
                and authorization.get("manifest_sha256") == stable_json_sha256(current_manifest))
            original_chain = False
            if authorization and authorization.get("authorization_id") and not matches_current:
                v6 = group_entry.get("v6") or {}
                published_group = ((((plan or {}).get("published_plan") or {}).get("groups") or {})
                                   .get(gid) or {})
                graph_ok = authorization.get("graph_sha256") in {
                    contract.plan_sha256, *contract.superseded_plan_sha256s}
                scope_ok = bool(
                    gid in contract.required_groups + contract.optional_groups
                    and published_group.get("task_ids")
                    and set(published_group["task_ids"])
                    == {str(t) for t in group_entry.get("task_ids") or []})
                v6_ok = not v6 or (
                    v6.get("authorization_id") == authorization.get("authorization_id")
                    and v6.get("revision_seq") == authorization.get("revision_seq")
                    and v6.get("artifact_manifest_sha256")
                    == authorization.get("manifest_sha256"))
                delegated = original.get("merge_audit_receipt") or {}
                delegated_ok = None
                if delegated:
                    audit = _tm().validate_merge_audit_receipt(
                        delegated, original.get("verification_evidence"), group_id=gid,
                        authorization_id=authorization.get("authorization_id"),
                        revision_seq=authorization.get("revision_seq"),
                        task_ids=v6.get("task_ids") or group_entry.get("task_ids"),
                        candidate_id=row.get("candidate_id"),
                        manifest_sha256=authorization.get("manifest_sha256"),
                        target_branch=(v6.get("delegation") or {}).get("target_branch"),
                    )
                    delegated_ok = bool(
                        audit["valid"]
                        and delegated.get("git_commit_sha") == commit
                        and delegated.get("git_tree_sha") == row["candidate_tree"]
                        and delegated.get("integration_base") == row.get("integration_base"))
                native_ok = None
                if independent:
                    native_ok = bool(
                        independent.get("authorization") == authorization
                        and independent.get("group_id") == gid
                        and independent.get("package_sha256") == row["package_sha256"]
                        and independent.get("candidate_id") == row.get("candidate_id")
                        and independent.get("candidate_commit") == commit
                        and independent.get("candidate_tree") == row.get("candidate_tree")
                        and independent.get("integration_base") == row.get("integration_base")
                        and independent.get("receipt_sha256") == stable_json_sha256(
                            {k: v for k, v in independent.items() if k != "receipt_sha256"}))
                if delegated_ok is False and native_ok and _tm()._delegated_evidence_ref_drift_only(
                        audit.get("errors"), delegated, original.get("verification_evidence")) \
                        and delegated.get("git_commit_sha") == commit \
                        and delegated.get("git_tree_sha") == row["candidate_tree"] \
                        and delegated.get("integration_base") == row.get("integration_base"):
                    # 旧批次兼容：dirty 复验覆盖 verification_evidence
                    # 致委托回执仅 evidence_ref 漂移；身份绑定全验 +
                    # 原生回执全验兜底，不免核验（见 helper 说明）。
                    delegated_ok = True
                evidence = [ok for ok in (delegated_ok, native_ok) if ok is not None]
                original_chain = bool(
                    graph_ok and scope_ok and v6_ok and evidence and all(evidence))
            if (not authorization or not authorization.get("authorization_id")
                    or not (matches_current or original_chain)
                    or _tm().head_tree(git, commit) != row.get("candidate_tree")
                    or synthetic or original.get("verification_mode") != "real"):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "原提交或原授权无法审计核验，须重建候选。",
                                       {"reason": "backfill_authorization_unverifiable", "candidate_commit": commit,
                                        "group_id": gid})
            verify_session, verify_bundle = session or original_session, bundle or original_bundle
            frozen = self._frozen_scenarios(project_id, spec_version, verify_session, verify_bundle, synthetic)
            effective_contract = self._effective_scenario_contract(project_id, spec_version, contract)
            _tm().verify_scenario_binding(git, head, effective_contract.scenario_files, complete=False)
            repro_key = stable_json_sha256({"audit_backfill": commit, **contract.identity})
            try:
                # Audit-backfill reverification retry: only machine-class
                # (NO_VERDICT/transport) failures retry, up to 5 attempts,
                # judged structurally (_backfill_*_is_machine_failure).
                # Semantic TECH_REJECTED never retries. Each failure is
                # logged so the cause is visible in run logs.
                outcome = None
                for attempt in range(1, 6):
                    try:
                        outcome = _tm().verify_package(
                            self._manager, git, self._verify_root(project_id, spec_version),
                            (session or original_session).model_copy(deep=True), bundle or original_bundle,
                            group_entry=group_entry, artifacts=artifacts, package_sha256=repro_key,
                            candidate_id=row["candidate_id"], qa_config=config, blob_store=self.blob_store,
                            approved_scenarios=frozen,
                            published_plan=(plan or {}).get("published_plan") if frozen is not None else None,
                        )
                    except Exception as exc:  # QA transport raises, not outcome
                        text = str(exc)
                        print(f"[backfill] {gid} attempt {attempt}/5 exception={text[:600]}",
                              flush=True)
                        # 只重试机器类（NO_VERDICT/传输）失败，结构化判定；
                        # 语义失败与文本含数字子串一律不重试。
                        if attempt == 5 or not _tm()._backfill_exception_is_machine_failure(exc):
                            raise
                        continue
                    if outcome.verdict == "TECH_ACCEPTED" and outcome.verification_mode == "real":
                        break
                    failure_text = str(getattr(outcome, "failure", "") or "")
                    print(f"[backfill] {gid} attempt {attempt}/5 verdict={outcome.verdict} "
                          f"mode={outcome.verification_mode} failure={failure_text[:6000]}",
                          flush=True)
                    # 语义 TECH_REJECTED/SUSPENDED 不重试：重试只会重复同一
                    # 判定并白烧真 API；机器类失败才进入下一 attempt。
                    if not _tm()._backfill_outcome_is_machine_failure(outcome):
                        break
                if outcome.verdict != "TECH_ACCEPTED" or outcome.verification_mode != "real":
                    raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "旧候选未通过当前审批场景复验。",
                                           {"reason": "backfill_reverification_failed", "candidate_commit": commit,
                                            "group_id": gid, "verdict": outcome.verdict,
                                            "verification_mode": outcome.verification_mode,
                                            "failure": str(getattr(outcome, "failure", "") or "")[:2000]})
                reverified_commit = outcome.candidate_commit
                outcome.candidate_commit = commit
                outcome.candidate_tree = row["candidate_tree"]
                outcome.integration_base = row["integration_base"]
                outcome.managed_outputs = sorted(
                    set(original.get("managed_outputs") or [])
                    | set(getattr(outcome, "managed_outputs", None) or []))
                outcome.tree_files = {**(original.get("tree_files") or {}),
                                      **(getattr(outcome, "tree_files", None) or {})}
                proof = _tm().build_candidate_receipt(
                    git, row, outcome, {**group_entry, "release_authorization": authorization},
                    artifacts, [], _tm().previous_writers(
                        git, row["integration_base"], packages,
                        extra_receipts=self._release_withdrawals(project_id, spec_version)),
                    contract=effective_contract, reverified_commit=reverified_commit,
                )
                self._bind_acceptance_receipt(proof, contract, project_id, spec_version, outcome)
            finally:
                git._run_git(["update-ref", "-d", candidate_ref_for(gid, repro_key)])
            proof.pop("receipt_sha256")
            proof.update(origin="audit_backfill", audit_id=audit_id,
                         reverified_against=head, original_receipt_sha256=stable_json_sha256(original))
            if is_legacy_unbound:
                proof["backfill_reason"] = "legacy_unbound_merged_package"
            proof["receipt_sha256"] = stable_json_sha256(proof)
            updated_receipt = {
                **original,
                "release_receipt": proof,
                "backfill_previous_receipt": original,
                "l1_reports": outcome.l1_reports,
                "l2_reports": outcome.l2_reports,
                "backfill_original_authorization": authorization,
                "backfill_verification": outcome.verification,
            }
            if is_legacy_unbound:
                updated_receipt["backfill_reason"] = "legacy_unbound_merged_package"
            row = self.store.update_package(
                project_id, spec_version, gid, row["package_sha256"],
                receipt=updated_receipt,
            )
            if is_legacy_unbound:
                self._emit(
                    project_id, spec_version, "total_legacy_receipt_backfilled",
                    {
                        "group_id": gid,
                        "package_sha256": row["package_sha256"],
                        "candidate_commit": commit,
                        "audit_id": audit_id,
                        "backfill_reason": "legacy_unbound_merged_package",
                        "release_binding": proof.get("release_binding"),
                        "receipt_sha256": proof.get("receipt_sha256"),
                        "reverified_against": head,
                    },
                )
            packages = [row if item.get("candidate_commit") == commit else item for item in packages]

    def _withdraw_failed_optionals(self, project_id, spec_version, contract):
        git = self._git(project_id, spec_version)
        packages = self.store.list_packages(project_id, spec_version)
        latest = self._latest_by_group(packages)
        plan = self.release_plan_provider(project_id, spec_version)
        for gid in contract.optional_groups:
            failed = latest.get(gid) or {}
            if failed.get("status") not in {"REJECTED", "SUSPENDED_REQ_DEFECT"}:
                continue
            head = _tm().clean_head(git)
            if not any(row["group_id"] == gid and row.get("candidate_commit")
                       and _tm().is_ancestor(git, row["candidate_commit"], head) for row in packages):
                continue
            failure_sha = stable_json_sha256({"package": failed["package_sha256"],
                                              "failure": failed.get("failure")})
            withdrawals = self._release_withdrawals(project_id, spec_version)
            if any(receipt["group_id"] == gid and receipt["failure_sha256"] == failure_sha
                   and _tm().is_ancestor(git, receipt["candidate_commit"], head) for receipt in withdrawals):
                self._supersede_withdrawn(project_id, spec_version, git, head, packages, gid)
                continue
            downstream, _source = self._downstream_closure(
                project_id, spec_version, gid, plan.get("groups"))
            if any((latest.get(dep) or {}).get("status") == TotalPackageStatus.MERGED.value
                   for dep in downstream):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "失败的可选组已有合流依赖方，不能安全撤除。",
                                       {"reason": "optional_withdrawal_has_dependents", "group_id": gid})
            history = _tm().verify_release_history(git, head, packages, extra_receipts=withdrawals)
            sources = _tm().optional_withdrawal_paths(history, gid)
            verify_root = self._verify_root(project_id, spec_version)
            verify_root.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="optional-withdrawal-", dir=verify_root, ignore_cleanup_errors=True) as temp:
                checkout = Path(temp) / "wt"
                if not git.create_worktree(checkout, head):
                    raise IntegrationError(ERR_WORKTREE_CREATE, "无法创建可选组撤除检出。")
                try:
                    for path, source in sources.items():
                        if source:
                            _tm().run_git(git, ["--literal-pathspecs", "restore", "--source", source,
                                          "--staged", "--worktree", "--", path], cwd=checkout)
                        elif (checkout / path).is_file():
                            _tm().run_git(git, ["--literal-pathspecs", "rm", "--", path], cwd=checkout)
                    manifest_path = checkout / TOTAL_MANIFEST_FILENAME
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    manifest["packages"] = [entry for entry in manifest["packages"] if entry["group_id"] != gid]
                    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8", newline="\n")
                    _tm().run_git(git, ["add", "--", TOTAL_MANIFEST_FILENAME], cwd=checkout)
                    _tm().run_git(git, ["commit", "--allow-empty", "-m", f"Withdraw failed optional group {gid}"],
                            cwd=checkout)
                    commit = _tm().run_git(git, ["rev-parse", "HEAD"], cwd=checkout)
                    receipt = _tm().build_withdrawal_receipt(git, gid, head, commit, sources, contract, failure_sha)
                    self.store.add_event(project_id, spec_version, "total_optional_withdrawal",
                                         receipt, source=TOTAL_EVENT_SOURCE)
                    _tm().publish_candidate(git, candidate_commit=commit, candidate_tree=receipt["candidate_tree"],
                                      integration_base=head)
                finally:
                    git.remove_worktree(checkout)
            self._sync_head(project_id, spec_version)
            self._supersede_withdrawn(project_id, spec_version, git, commit, packages, gid)

    def _supersede_withdrawn(self, project_id, spec_version, git, head, packages, group_id):
        for row in packages:
            if (row["group_id"] == group_id and row["status"] in {"MERGED", "DIRTY"}
                    and row.get("candidate_commit") and _tm().is_ancestor(git, row["candidate_commit"], head)):
                self.store.update_package(
                    project_id, spec_version, group_id, row["package_sha256"],
                    status=TotalPackageStatus.SUPERSEDED.value, promotion_pending=False,
                )

    def _release_gate(self, project_id, spec_version, git, head, *, engine=None):
        contract = self._release_contract(project_id, spec_version)
        if contract.engine not in RELEASE_ENTRY_ENGINES or (engine and engine != contract.engine):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "所选引擎没有匹配的真实入口发布验收。",
                                   {"reason": "release_entry_unsupported", "engine": engine or contract.engine})
        packages = self.store.list_packages(project_id, spec_version)
        latest = self._latest_by_group(packages)
        missing = [gid for gid in contract.required_groups
                   if (latest.get(gid) or {}).get("status") != TotalPackageStatus.MERGED.value]
        if missing:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "必需组尚未全部合流。",
                                   {"reason": "required_groups_incomplete", "missing_groups": missing})
        history = _tm().verify_release_history(git, head, packages,
                                         extra_receipts=self._release_withdrawals(project_id, spec_version))
        approved_groups = set(contract.required_groups + contract.optional_groups)
        current_plan = self.release_plan_provider(project_id, spec_version)
        published = current_plan.get("published_plan") or {}
        effective = self._effective_scenario_contract(project_id, spec_version, contract)
        acceptance_evidence = _tm().published_acceptance_evidence(published)
        group_task_evidence = {}
        withdrawals = self._release_withdrawals(project_id, spec_version)
        for gid in contract.optional_groups:
            failed = latest.get(gid) or {}
            if failed.get("status") == TotalPackageStatus.MERGED.value:
                continue
            if not any(row["group_id"] == gid and row.get("candidate_commit")
                       and _tm().is_ancestor(git, row["candidate_commit"], head) for row in packages):
                continue
            failed_identity = stable_json_sha256({"package": failed.get("package_sha256"),
                                                  "failure": failed.get("failure")})
            if not any(receipt["group_id"] == gid and receipt["failure_sha256"] == failed_identity
                       and receipt["receipt_sha256"] in history["receipts"] for receipt in withdrawals):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "失败的可选组尚未安全撤除。",
                                       {"reason": "optional_withdrawal_required", "group_id": gid})
        for gid, row in latest.items():
            if row["status"] != TotalPackageStatus.MERGED.value:
                continue
            receipt = row.get("receipt") or {}
            independent = receipt.get("release_receipt") or {}
            dispatch = (current_plan.get("dispatched") or {}).get(gid) or {}
            manifest = dispatch.get("manifest") or {}
            authorization = independent.get("authorization") or {}
            # audit_backfill 回执绑定原授权（重派单后与当前 manifest
            # 必然不同）：以回填时核验过的 backfill_original_authorization
            # 为准（verify_release_history 已校验一致），不要求等于
            # 当前派单；原生回执仍须绑定当前 manifest。
            if independent.get("origin") == "audit_backfill":
                authorization_ok = bool(
                    authorization
                    and authorization == receipt.get("backfill_original_authorization"))
            else:
                authorization_ok = bool(
                    manifest.get("authorization_id")
                    and authorization.get("authorization_id") == manifest["authorization_id"]
                    and authorization.get("manifest_sha256") == stable_json_sha256(manifest))
            # 历史 rework_stop 已被 L2 TECH_ACCEPTED 当前包 supersede
            # 时不阻断发布门（与 _completion_blockers 同口径，波69/79）。
            _audit = ((dispatch.get("delivery") or {}).get("e8_audit") or {})
            _accepted = (_audit.get("status") == "TECH_ACCEPTED"
                         and _audit.get("package_sha256") == row["package_sha256"])
            if (gid not in approved_groups or not row.get("candidate_commit")
                    or (dispatch.get("rework_stop") and not _accepted)
                    or any(old.get("package_sha256") == row["package_sha256"]
                           for old in dispatch.get("revoked_deliveries") or [])
                    or independent.get("receipt_sha256") not in history["receipts"]
                    or not contract.binding_matches(independent.get("release_binding"))
                    or not authorization_ok
                    or receipt.get("verification_mode") != "real"):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "组缺少绑定当前审批的有效合流回执。",
                                       {"reason": "active_candidate_receipt_invalid", "group_id": gid})
            l1 = receipt.get("l1_reports") or {}
            l2 = receipt.get("l2_reports") or {}
            tasks = published["groups"][gid]["task_ids"]
            task_sha = stable_json_sha256({"l1": l1, "l2": l2})
            if (independent.get("acceptance_basis_sha256") != acceptance_evidence["acceptance_basis_sha256"]
                    or independent.get("task_evidence_sha256") != task_sha
                    or any(l1.get(tid, {}).get("passed") is not True
                           or l2.get(tid, {}).get("decision") != "PASS" for tid in tasks)):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "组验收证据缺失或与当前依据不符。",
                                       {"reason": "group_task_evidence_invalid", "group_id": gid})
            group_task_evidence[gid] = task_sha
            v6 = ((((row.get("payload") or {}).get("group_entry") or {}).get("v6")) or {})
            if is_delegated(v6):
                audit_receipt = receipt.get("merge_audit_receipt") or {}
                audit = _tm().validate_merge_audit_receipt(
                    audit_receipt, receipt.get("verification_evidence"), group_id=gid,
                    authorization_id=v6.get("authorization_id"), revision_seq=v6.get("revision_seq"),
                    task_ids=v6.get("task_ids"), candidate_id=row.get("candidate_id"),
                    manifest_sha256=v6.get("artifact_manifest_sha256"),
                    target_branch=v6["delegation"]["target_branch"],
                )
                drift_compat = (
                    independent.get("origin") == "audit_backfill"
                    and _tm()._delegated_evidence_ref_drift_only(
                        audit.get("errors"), audit_receipt,
                        receipt.get("verification_evidence")))
                if ((not audit["valid"] and not drift_compat)
                        or audit_receipt.get("git_commit_sha") != row["candidate_commit"]
                        or audit_receipt.get("git_tree_sha") != row["candidate_tree"]):
                    raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "委托合流回执无效。",
                                           {"reason": "delegated_receipt_invalid", "group_id": gid})
        active_tasks = {tid for gid, row in latest.items()
                        if row["status"] == TotalPackageStatus.MERGED.value
                        for tid in published["groups"][gid]["task_ids"]}
        active_scenarios = {f"{get_scenario_dir(task['req_id'])}index.yaml"
                            for task in published["acceptance"]["acceptance_basis"]["task_acceptance"]["tasks"]
                            if task["task_id"] in active_tasks and task["kind"] == "SYS" and task["req_id"]}
        _tm().verify_scenario_binding(
            git, head, {path: effective.scenario_files[path] for path in sorted(active_scenarios)}, complete=True)
        gate = {**contract.identity, "plan_version": published["plan_version"],
                "history_sha256": stable_json_sha256(history), "history_receipts": history["receipts"],
                "acceptance_evidence": acceptance_evidence,
                "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
                "group_task_evidence": group_task_evidence}
        return contract, gate

    def run_qa_final(
        self,
        project_id: str,
        spec_version: str,
        *,
        triggered_by: str = TOTAL_EVENT_SOURCE,
        session=None,
        bundle=None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> QaFinalReport:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        sess_in = _coerce_session(session)
        bund_in = _coerce_bundle(bundle)
        with self._lock_for(project_id, spec_version):
            row = self._ensure_integration(
                project_id, spec_version, session=sess_in, bundle=bund_in
            )
            if row.get("state") == TotalIntegrationState.RELEASED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT, "总工程已 RELEASED，不能再跑 QA-FINAL。", {}
                )
            completion = row.get("completion")
            if completion and int(completion.get("rework_generation") or 0) != self._rework_generation(row):
                # Stale completion from before a rework: it must not carry
                # QA-FINAL (or the release gate) under the new generation.
                self.store.update_integration(
                    project_id, spec_version, completion=None,
                    state=TotalIntegrationState.COLLECTING.value,
                )
                row = self.store.get_integration(project_id, spec_version) or row
            if not row.get("completion"):
                self._maybe_auto_complete(project_id, spec_version)
                row = self.store.get_integration(project_id, spec_version) or row
            if not row.get("completion"):
                blockers, missing, merged_count = self._completion_blockers(
                    project_id, spec_version
                )
                dirty = blockers.get(TotalPackageStatus.DIRTY.value) or []
                seam_limit = blockers.get("SEAM_REWORK_LIMIT_REACHED") or []
                seam_missing = blockers.get("SEAM_RECEIPTS_MISSING_OR_FAILED") or []
                if seam_limit and len(blockers) == 1:
                    raise IntegrationError(
                        ERR_SEAM_REWORK_LIMIT_REACHED,
                        f"QA-FINAL 前置不满足：接缝检查点连续返工达上限 {seam_limit}。",
                        {"blocking_checkpoints": seam_limit, "blockers": blockers},
                    )
                if seam_missing and len(blockers) == 1:
                    raise IntegrationError(
                        ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
                        f"QA-FINAL 前置不满足：当前 head 缺少必需的接缝 PASS 回执 {seam_missing}。",
                        {"blocking_checkpoints": seam_missing, "blockers": blockers},
                    )
                if dirty and len(blockers) == 1:
                    raise IntegrationError(
                        ERR_TOTAL_DIRTY_PACKAGES,
                        f"QA-FINAL 前置不满足：下游组标脏待复验 {dirty}。",
                        {"blocking_groups": dirty, "blockers": blockers},
                    )
                raise IntegrationError(
                    ERR_TOTAL_NOT_COMPLETE,
                    "QA-FINAL 前置不满足：尚未完成（清单未齐且未宣布交完）或存在阻塞包。",
                    {"blocking_groups": sorted({g for gs in blockers.values() for g in gs}),
                     "blockers": blockers, "missing_expected": missing,
                     "merged_count": merged_count},
                )
            self._raise_if_blocked(project_id, spec_version, "run_qa_final")
            # Refuse live->mock QA fallback before any state change, so a
            # blocked config leaves the integration untouched (not stuck in
            # QA_FINAL_RUNNING).
            config = self._qa_config(project_id)
            if not _tm().is_mock_qa_config(config):
                contract = self._release_contract(project_id, spec_version, required=False)
                if contract:
                    current_session, current_bundle, synthetic = self._qa_context(
                        project_id, spec_version, sess_in, bund_in)
                    try:
                        self._frozen_scenarios(project_id, spec_version, current_session, current_bundle, synthetic)
                    except IntegrationError:
                        # The locked runner records the context rejection as the QA report.
                        pass
                    else:
                        self._backfill_release_receipts(
                            project_id, spec_version, contract, current_session, current_bundle, config,
                            progress_cb=progress_cb)
                        self._withdraw_failed_optionals(project_id, spec_version, contract)
            prev_state = str(row.get("state") or TotalIntegrationState.COLLECTING.value)
            self.store.update_integration(
                project_id, spec_version,
                state=TotalIntegrationState.QA_FINAL_RUNNING.value,
            )
            try:
                return self._run_qa_final_locked(
                    project_id, spec_version, triggered_by=triggered_by,
                    session=sess_in, bundle=bund_in, progress_cb=progress_cb,
                )
            except Exception:
                try:
                    cur_row = self.store.get_integration(project_id, spec_version)
                    if cur_row and cur_row.get("state") == TotalIntegrationState.QA_FINAL_RUNNING.value:
                        self.store.update_integration(
                            project_id, spec_version,
                            state=prev_state,
                        )
                except Exception as rb_exc:
                    logger.warning(
                        "Failed to roll back QA_FINAL_RUNNING [project=%s spec=%s]: %s",
                        project_id, spec_version, rb_exc,
                    )
                raise

    def _qa_context(
        self, project_id: str, spec_version: str,
        session: Optional[SessionState], bundle: Optional[HandoffBundle],
    ) -> Tuple[SessionState, HandoffBundle, bool]:
        if session is None or bundle is None:
            for row in reversed(self.store.list_packages(project_id, spec_version)):
                payload = row.get("payload") or {}
                if session is None:
                    session = _coerce_session(payload.get("session"))
                if bundle is None:
                    bundle = _coerce_bundle(payload.get("bundle"))
                if session is not None and bundle is not None:
                    break
        sess, synthetic_session = _tm().ensure_session(project_id, spec_version, session)
        sess = sess.model_copy(deep=True)
        _tm().ensure_task(sess, "QA-FINAL")
        bund, synthetic_bundle = _tm().ensure_bundle(project_id, spec_version, bundle, sess)
        return sess, bund, synthetic_session or synthetic_bundle

    def _collect_visual_report(
        self,
        checkout: Path,
        bundle: Optional[HandoffBundle],
        engine: Optional[str],
        output_dir: Path,
        release_contract: Any = None,
    ) -> Dict[str, Any]:
        """Run real-mode visual keyframe capture + 8 deterministic L1 checks."""
        from se_contracts import limits as _limits
        from se_contracts.visual_checks import (
            evaluate_visual_l1_checks,
            visual_gate_v1_enabled,
        )
        from se_contracts.visual_contract import compile_visual_style_contract
        from .html_release_entry import capture_html_visual_bundle

        engine_id = str(engine or "").strip().lower()
        art_gc = (
            getattr(getattr(bundle, "art_requirements", None), "global_constraints", {})
            if bundle is not None
            else {}
        )
        if not isinstance(art_gc, dict):
            art_gc = {}
        explicit_contract = bool(
            art_gc.get("palette_tokens") or art_gc.get("render_mode")
        )
        base_report: Dict[str, Any] = {
            "schema_version": "visual_l1_report/v1",
            "enabled": bool(visual_gate_v1_enabled()),
            "explicit_contract": explicit_contract,
            "engine": engine_id or None,
            "captured": False,
            "skip_reason": "",
            "passed": None,
            "failed_checks": [],
            "warnings": [],
        }
        if not base_report["enabled"]:
            base_report["skip_reason"] = "SE_VISUAL_GATE_V1_disabled"
            return base_report
        if engine_id not in ("html5-web", "web-canvas-ts"):
            base_report["skip_reason"] = "engine_not_supported"
            return base_report
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        gdd_summary: Dict[str, Any] = {}
        try:
            gdd_summary["scope_tier"] = getattr(getattr(bundle, "manifest", None), "scope_tier", "")
            sys_gc = getattr(getattr(bundle, "system_requirements", None), "global_constraints", {}) or {}
            nfr = sys_gc.get("non_functional_targets", {}) if isinstance(sys_gc, dict) else {}
            if isinstance(nfr, dict):
                for key in ("min_supported_resolution", "base_aspect_ratio"):
                    if key in nfr:
                        gdd_summary[key] = nfr[key]
        except Exception:
            gdd_summary = {}
        contract = compile_visual_style_contract(
            art_gc, gdd_summary=gdd_summary, engine=engine_id
        )
        art_index: Any = None
        generated_dir = Path(checkout) / "game" / "src" / "generated"
        art_json = generated_dir / "art_index.json"
        art_yaml = generated_dir / "art_index.yaml"
        try:
            if art_json.is_file():
                art_index = json.loads(art_json.read_text(encoding="utf-8", errors="replace"))
            elif art_yaml.is_file():
                import yaml  # local import keeps optional dependency surface small

                art_index = yaml.safe_load(art_yaml.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            base_report["warnings"].append(f"art_index_read_failed:{type(exc).__name__}:{exc}")
        capture = capture_html_visual_bundle(
            Path(checkout) / "game",
            output_dir,
            contract=release_contract,
            visual_style_contract=contract,
            timeout_sec=float(_limits.VISUAL_CAPTURE_TIMEOUT_SEC_DEFAULT),
            engine=engine_id,
        )
        capture_data = capture.model_dump(mode="json")
        bundle_path = output_dir / "visual_capture_bundle.json"
        try:
            bundle_path.write_text(
                json.dumps(capture_data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass
        base_report.update({
            "captured": bool(capture.captured),
            "skip_reason": capture.skip_reason or "",
            "warnings": [*base_report["warnings"], *list(capture.warnings or [])],
            "capture_bundle_path": str(bundle_path),
            "elapsed_ms": capture.elapsed_ms,
            "viewport": dict(capture.viewport or {}),
            "frame_states": [f.state for f in capture.frames],
            "frames": [
                {
                    "state": f.state,
                    "path": f.path,
                    "width": f.width,
                    "height": f.height,
                    "sha256": f.sha256,
                    "canvas_stats": f.canvas_stats,
                    "drawn_assets_count": len(f.drawn_assets),
                }
                for f in capture.frames[: int(_limits.VISUAL_QA_REPORT_MAX_FRAMES)]
            ],
            "visual_style_contract": {
                "schema_version": contract.get("schema_version"),
                "render_mode": contract.get("render_mode"),
                "palette_tokens": contract.get("palette_tokens"),
                "layout_spec": contract.get("layout_spec"),
                "compiled_from_defaults": contract.get("compiled_from_defaults"),
                "contrast_baseline": contract.get("contrast_baseline"),
            },
        })
        if not capture.captured:
            return base_report
        l1 = evaluate_visual_l1_checks(
            capture,
            visual_style_contract=contract,
            art_index=art_index,
        )
        base_report.update({
            "passed": bool(l1.passed),
            "failed_checks": list(l1.failed_checks),
            "checks": l1.model_dump(mode="json"),
        })
        return base_report

    def _collect_previous_visual_vlm_rounds(
        self, project_id: str, spec_version: str
    ) -> List[Dict[str, Any]]:
        """Extract prior REVIEWED VLM visual reviews from QA-FINAL history."""
        from se_contracts import limits as _limits

        try:
            history = read_qa_final_history(
                self.store,
                project_id,
                spec_version,
                limit=int(_limits.VISUAL_VLM_HISTORY_SCAN_LIMIT),
            )
        except Exception:
            return []
        rounds: List[Dict[str, Any]] = []
        for entry in history:
            rep = entry.get("report") if isinstance(entry, dict) else None
            if not isinstance(rep, dict):
                continue
            vrep = rep.get("visual_report")
            if not isinstance(vrep, dict):
                continue
            vlm = vrep.get("visual_vlm_review")
            if (
                isinstance(vlm, dict)
                and str(vlm.get("visual_vlm_status") or "").strip().upper() == "REVIEWED"
            ):
                rounds.append(vlm)
        return rounds

    def _vision_fallback_candidates(
        self, qa_config: Optional[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Best-effort vision-capable fallback candidates from the local model pool."""
        cfg = qa_config if isinstance(qa_config, dict) else {}
        primary_model = str(cfg.get("model") or "").strip()
        fallback_model = str(cfg.get("fallback_model") or "").strip()
        exclude = [m for m in (primary_model, fallback_model) if m]
        try:
            import model_library as _ml

            store = _ml.ModelPoolStore()
            picked = store.pick_vision_capable_fallback(
                exclude_models=exclude,
                exclude_families=exclude,
                probe_unverified=False,
            )
            return [picked] if isinstance(picked, dict) else []
        except Exception:
            return []

    def _augment_visual_report_with_vlm(
        self,
        visual_report_data: Optional[Dict[str, Any]],
        *,
        project_id: str,
        spec_version: str,
        qa_config: Optional[Dict[str, Any]],
        is_mock: bool,
        legacy_plan: bool,
        upstream_mock_groups: List[str],
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Run Phase 2 multimodal VLM visual review & 5-guardrail gate when L1 visual passes."""
        if not isinstance(visual_report_data, dict):
            return visual_report_data
        if is_mock or upstream_mock_groups:
            return visual_report_data
        if not visual_report_data.get("enabled") or not visual_report_data.get("captured"):
            return visual_report_data
        if legacy_plan or not visual_report_data.get("explicit_contract"):
            return visual_report_data

        from se_contracts.visual_review import (
            VISUAL_REVIEW_SCHEMA_VERSION,
            evaluate_visual_review_gate,
        )

        # 省钱硬规则：L1 8 项 0-Token 视觉硬门已失败时，跳过 VLM 调用，直接以 L1 客观缺陷阻断。
        if visual_report_data.get("passed") is False:
            visual_report_data["visual_vlm_status"] = "SKIPPED_L1_FAILED"
            visual_report_data["visual_vlm_review"] = {
                "schema_version": VISUAL_REVIEW_SCHEMA_VERSION,
                "visual_vlm_status": "SKIPPED_L1_FAILED",
                "verdict": "NO_VERDICT",
                "summary": "L1 确定性视觉硬门未通过，已跳过多模态 VLM 评审以节省费用。",
            }
            return visual_report_data

        capture_bundle_obj: Any = None
        bundle_path_str = str(visual_report_data.get("capture_bundle_path") or "").strip()
        if bundle_path_str:
            bp = Path(bundle_path_str)
            try:
                if bp.is_file():
                    capture_bundle_obj = json.loads(bp.read_text(encoding="utf-8"))
            except Exception:
                capture_bundle_obj = None
        if not isinstance(capture_bundle_obj, dict):
            capture_bundle_obj = {
                "captured": bool(visual_report_data.get("captured")),
                "frames": list(visual_report_data.get("frames") or []),
                "viewport": dict(visual_report_data.get("viewport") or {}),
            }

        self._emit_qa_final_progress(
            {
                "stage": "visual_vlm_review",
                "status": "running",
                "label": "正在运行多模态 VLM 视觉看图评审",
            },
            progress_cb=progress_cb,
        )

        previous_rounds = self._collect_previous_visual_vlm_rounds(project_id, spec_version)
        visual_round = len(previous_rounds)
        fallback_candidates = self._vision_fallback_candidates(qa_config)
        vlm_result = _tm().run_visual_vlm_review(
            capture_bundle_obj,
            visual_style_contract=visual_report_data.get("visual_style_contract"),
            l1_report=visual_report_data.get("checks"),
            qa_config=qa_config or {},
            fallback_candidates=fallback_candidates,
            is_mock_mode=False,
            game_context={
                "project_id": project_id,
                "spec_version": spec_version,
                "engine": visual_report_data.get("engine"),
            },
        )
        gate_decision = evaluate_visual_review_gate(
            vlm_result,
            visual_round=visual_round,
            previous_rounds=previous_rounds,
            l1_passed=True,
        )
        vlm_dict = (
            vlm_result.model_dump(mode="json")
            if hasattr(vlm_result, "model_dump")
            else dict(vlm_result or {})
        )
        gate_dict = gate_decision.model_dump(mode="json")
        visual_report_data["visual_vlm_status"] = str(vlm_dict.get("visual_vlm_status") or "")
        visual_report_data["visual_vlm_review"] = vlm_dict
        visual_report_data["visual_gate_decision"] = gate_dict
        visual_report_data["visual_disposition_required"] = bool(gate_decision.disposition_required)
        visual_report_data["visual_rework_guidance"] = list(gate_decision.rework_guidance)
        if gate_decision.disposition_required:
            visual_report_data["disposition_hint"] = "WAITING_DISPOSITION"
        return visual_report_data

    def _maybe_run_qa_final_visual_polish(
        self,
        checkout: Path,
        visual_report_data: Optional[Dict[str, Any]],
        *,
        project_id: str,
        spec_version: str,
        engine: Optional[str],
        head_commit: Optional[str],
        head_tree: Optional[str],
        qa_config: Optional[Dict[str, Any]],
        release_contract: Any,
        output_dir: Path,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Optional controlled VISUAL-POLISH hook (Phase 3A).

        Only runs when a ``visual_polish_runner`` was injected into ``TotalMerger`` and
        ``SE_VISUAL_POLISH_V1`` is enabled. Default ``visual_polish_runner=None`` keeps
        every existing QA-FINAL path byte-for-byte compatible.
        """
        runner = getattr(self, "visual_polish_runner", None)
        if runner is None or not isinstance(visual_report_data, dict):
            return visual_report_data
        from se_contracts import limits as _limits
        from .visual_polish import visual_polish_v1_enabled

        if not visual_polish_v1_enabled():
            visual_report_data["visual_polish_status"] = "disabled_by_env"
            return visual_report_data
        if not visual_report_data.get("captured"):
            visual_report_data["visual_polish_status"] = "skipped_visual_not_captured"
            return visual_report_data
        gate = (
            visual_report_data.get("visual_gate_decision")
            if isinstance(visual_report_data.get("visual_gate_decision"), dict)
            else {}
        )
        needs_polish = bool(
            visual_report_data.get("passed") is False
            or visual_report_data.get("visual_disposition_required")
            or (
                isinstance(gate, dict)
                and (
                    gate.get("blocking")
                    or gate.get("disposition_required")
                    or str(gate.get("action") or "") in ("rework", "optional_polish")
                    or int(gate.get("p0_count") or 0) > 0
                )
            )
        )
        if not needs_polish:
            visual_report_data["visual_polish_status"] = "not_needed"
            return visual_report_data

        try:
            output_path = Path(output_dir)
            output_path.mkdir(parents=True, exist_ok=True)
        except OSError:
            output_path = Path(output_dir)
        context: Dict[str, Any] = {
            "project_id": project_id,
            "spec_version": spec_version,
            "engine": engine,
            "checkout": str(checkout),
            "logic_green_baseline": {
                "head_commit": head_commit,
                "head_tree": head_tree,
                "worktree": str(checkout),
            },
            "visual_style_contract": copy.deepcopy(
                visual_report_data.get("visual_style_contract") or {}
            ),
            "initial_visual_report": copy.deepcopy(visual_report_data),
            "qa_config": copy.deepcopy(qa_config or {}),
            "release_contract": release_contract,
            "output_dir": str(output_path),
        }
        self._emit_qa_final_progress(
            {
                "stage": "visual_polish",
                "status": "running",
                "label": "正在执行受限表现层视觉打磨（零逻辑回归原子回滚锁）",
            },
            progress_cb=progress_cb,
        )

        import inspect

        def _call_runner(fn, checkout_path: Path, ctx: Dict[str, Any]):
            mapping = {
                "checkout": checkout_path,
                "worktree": checkout_path,
                "workspace": checkout_path,
                "context": ctx,
                "payload": ctx,
                "ctx": ctx,
            }
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                return fn(checkout_path, ctx)
            params = list(sig.parameters.values())
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
                return fn(checkout=checkout_path, context=ctx)
            positional = [
                p for p in params
                if p.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            kwargs = {
                p.name: mapping[p.name]
                for p in params
                if p.name in mapping
                and p.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                )
            }
            if len(positional) >= 2:
                return fn(checkout_path, ctx)
            if len(positional) == 1 and positional[0].name in mapping:
                return fn(mapping[positional[0].name])
            if kwargs:
                return fn(**kwargs)
            if len(positional) == 1:
                return fn(checkout_path)
            return fn()

        try:
            raw_result = _call_runner(runner, Path(checkout), context)
        except Exception as exc:
            err_text = _limits.clip_head_tail(
                f"{type(exc).__name__}: {exc}", int(_limits.VISUAL_POLISH_REASON_CHARS)
            )
            visual_report_data["visual_polish_status"] = "error"
            visual_report_data["visual_polish_error"] = err_text
            return visual_report_data
        result_dict = raw_result if isinstance(raw_result, dict) else {}
        status = str(result_dict.get("status") or "").strip()
        accepted = bool(result_dict.get("accepted")) or status.lower() in ("passed", "accepted")
        history = result_dict.get("polish_history")
        if not isinstance(history, list):
            history = result_dict.get("history") if isinstance(result_dict.get("history"), list) else []
        frames = result_dict.get("before_after_frames")
        if not isinstance(frames, dict):
            frames = {}
        visual_report_data["visual_polish"] = result_dict
        visual_report_data["polish_history"] = history
        visual_report_data["before_after_frames"] = frames
        visual_report_data["visual_polish_status"] = status or ("accepted" if accepted else "unknown")
        visual_report_data["visual_polish_accepted"] = accepted
        visual_report_data["visual_polish_rounds_attempted"] = int(
            result_dict.get("rounds_attempted") or len(history)
        )
        visual_report_data["visual_polish_rollback_reason"] = str(
            result_dict.get("rollback_reason") or ""
        )
        visual_report_data["visual_polish_disposition_required"] = bool(
            result_dict.get("disposition_required")
        )
        final_report = result_dict.get("final_visual_report")
        if accepted and isinstance(final_report, dict):
            for key in (
                "passed",
                "failed_checks",
                "checks",
                "frames",
                "capture_bundle_path",
                "viewport",
                "visual_style_contract",
            ):
                if key in final_report:
                    visual_report_data[key] = copy.deepcopy(final_report[key])
            visual_report_data["visual_rework_guidance"] = list(
                final_report.get("visual_rework_guidance") or []
            )
            visual_report_data["visual_disposition_required"] = bool(
                final_report.get("visual_disposition_required")
                or result_dict.get("disposition_required")
            )
            if isinstance(final_report.get("visual_gate_decision"), dict):
                visual_report_data["visual_gate_decision"] = copy.deepcopy(
                    final_report["visual_gate_decision"]
                )
            else:
                # Drop stale pre-polish blocking gate; L1 verdict/final report is authoritative.
                visual_report_data.pop("visual_gate_decision", None)
            visual_report_data["visual_vlm_status"] = str(
                final_report.get("visual_vlm_status") or "NOT_REVIEWED_AFTER_POLISH"
            )
            if isinstance(final_report.get("visual_vlm_review"), dict):
                visual_report_data["visual_vlm_review"] = copy.deepcopy(
                    final_report["visual_vlm_review"]
                )
            else:
                visual_report_data["visual_vlm_review"] = {
                    "schema_version": "visual_review/v1",
                    "visual_vlm_status": visual_report_data["visual_vlm_status"],
                    "verdict": "PASS",
                    "summary": "表现层打磨后重新采集视觉 L1 已通过（未重新调用 VLM）。",
                }
        elif result_dict.get("disposition_required"):
            visual_report_data["visual_disposition_required"] = True
            visual_report_data["disposition_hint"] = "WAITING_DISPOSITION"
        return visual_report_data

    def _visual_evidence_dir(self, project_id: str) -> Path:
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", str(project_id or "")) or "project"
        return Path(self.state_root) / safe_project / "evidence" / "visual"

    def _persist_visual_evidence_frames(
        self,
        project_id: str,
        visual_report_data: Optional[Dict[str, Any]],
        *,
        tag: str,
    ) -> Optional[Dict[str, Any]]:
        """Persist bounded keyframe PNGs to ``<state_root>/<project>/evidence/visual/``.

        Writes only whitelisted relative ``evidence_filename`` values onto frame entries so
        the UI/API never needs or receives raw local absolute paths.
        """
        if not isinstance(visual_report_data, dict):
            return visual_report_data
        from se_contracts import limits as _limits

        max_files = int(_limits.VISUAL_EVIDENCE_MAX_FILES_PER_REPORT)
        max_primary = int(_limits.VISUAL_VLM_MAX_FRAMES)
        max_bytes = int(_limits.VISUAL_EVIDENCE_MAX_BYTES)
        max_name_chars = int(_limits.VISUAL_EVIDENCE_MAX_FILENAME_CHARS)
        allowed_suffixes = {".png", ".jpg", ".jpeg", ".webp"}

        safe_tag = re.sub(r"[^A-Za-z0-9_-]", "_", str(tag or "run")).strip("_")[:32] or "run"
        evidence_dir = self._visual_evidence_dir(project_id)
        try:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            if evidence_dir.is_symlink():
                return visual_report_data
            evidence_root = evidence_dir.resolve()
        except OSError:
            return visual_report_data

        copied_by_src: Dict[str, str] = {}
        persisted_names: List[str] = []

        def _copy_frame(entry: Dict[str, Any], role_prefix: str, idx: int) -> None:
            if not isinstance(entry, dict):
                return
            raw_path = str(entry.get("path") or "").strip()
            if not raw_path:
                return
            src = Path(raw_path)
            try:
                if src.is_symlink() or not src.is_file():
                    return
                src_resolved = src.resolve()
                src_key = str(src_resolved)
            except OSError:
                return
            if src_key in copied_by_src:
                entry["evidence_filename"] = copied_by_src[src_key]
                return
            if len(persisted_names) >= max_files:
                return
            suffix = src_resolved.suffix.lower()
            if suffix not in allowed_suffixes:
                return
            try:
                size = src_resolved.stat().st_size
                if size <= 0 or size > max_bytes:
                    return
                raw_bytes = src_resolved.read_bytes()
            except OSError:
                return
            if not raw_bytes or len(raw_bytes) > max_bytes:
                return
            state_slug = re.sub(
                r"[^A-Za-z0-9_-]",
                "_",
                str(entry.get("state") or entry.get("frame") or f"frame{idx}"),
            ).strip("_")[:32] or f"frame{idx}"
            base_name = f"qa_final_{safe_tag}_{role_prefix}_{idx:02d}_{state_slug}{suffix}"
            if len(base_name) > max_name_chars:
                trim_len = max(8, max_name_chars - len(suffix))
                base_name = f"{base_name[:trim_len]}{suffix}"
            dest = evidence_dir / base_name
            try:
                dest_resolved = dest.resolve()
                if not dest_resolved.is_relative_to(evidence_root):
                    return
                tmp_dest = evidence_dir / f".tmp_{base_name}"
                tmp_dest.write_bytes(raw_bytes)
                tmp_dest.replace(dest)
            except OSError:
                return
            copied_by_src[src_key] = base_name
            persisted_names.append(base_name)
            entry["evidence_filename"] = base_name

        raw_frames = visual_report_data.get("frames")
        if isinstance(raw_frames, list):
            for idx, frame in enumerate(raw_frames[:max_primary]):
                _copy_frame(frame, "frame", idx)

        ba = visual_report_data.get("before_after_frames")
        if isinstance(ba, dict):
            for side in ("before", "after"):
                side_frames = ba.get(side)
                if isinstance(side_frames, list):
                    for idx, frame in enumerate(side_frames[:max_primary]):
                        _copy_frame(frame, side, idx)

        if persisted_names:
            visual_report_data["evidence_files"] = list(persisted_names)
        return visual_report_data

    def _run_qa_final_locked(
        self, project_id: str, spec_version: str, *,
        triggered_by: str, session: Optional[SessionState], bundle: Optional[HandoffBundle],
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> QaFinalReport:
        git = self._git(project_id, spec_version)
        # Stamp the report with the generation QA started under; a rework
        # landing mid-QA bumps the generation and the report goes stale.
        rework_generation = self._rework_generation(
            self.store.get_integration(project_id, spec_version))
        head_commit = _tm().clean_head(git)  # dirty total repo: machine-class, retryable
        head_tree_value = _tm().head_tree(git, head_commit)
        sess, bund, synthetic = self._qa_context(project_id, spec_version, session, bundle)
        qa_config = self._qa_config(project_id)
        is_mock = _tm().is_mock_qa_config(qa_config)
        visual_report_data: Optional[Dict[str, Any]] = None
        if is_mock:
            from se_contracts.visual_checks import visual_gate_v1_enabled

            art_gc_mock = (
                getattr(getattr(bund, "art_requirements", None), "global_constraints", {})
                if bund is not None
                else {}
            )
            visual_report_data = {
                "schema_version": "visual_l1_report/v1",
                "enabled": bool(visual_gate_v1_enabled()),
                "explicit_contract": bool(
                    isinstance(art_gc_mock, dict)
                    and (art_gc_mock.get("palette_tokens") or art_gc_mock.get("render_mode"))
                ),
                "engine": getattr(getattr(sess, "tech_profile", None), "engine_plugin_id", None),
                "captured": False,
                "skip_reason": "mock_mode",
                "passed": None,
                "failed_checks": [],
                "warnings": [],
            }
        context_error = None
        if not is_mock:
            try:
                self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
            except IntegrationError as exc:
                context_error = exc
        packages = self.store.list_packages(project_id, spec_version)
        latest = self._latest_by_group(packages)
        current_plan = self._current_plan(project_id, spec_version)
        groups = (current_plan.get("published_plan") or {}).get("groups") or {}
        # A formal scope can omit only explicitly optional groups. The release
        # gate independently requires every required group and audits withdrawals.
        omitted_tasks = {tid for gid, entry in groups.items() if entry.get("required") is False
                         and (latest.get(gid) or {}).get("status") != TotalPackageStatus.MERGED.value
                         for tid in entry["task_ids"]}
        if is_mock:
            merged_tasks = {tid for row in latest.values() if row["status"] == TotalPackageStatus.MERGED.value
                            for tid in ((row.get("payload") or {}).get("group_entry") or {}).get("task_ids", [])}
            if merged_tasks:
                omitted_tasks = set(sess.tasks) - merged_tasks
        scoped_out_sys = []
        for tid in sorted(omitted_tasks):
            task = sess.tasks.get(tid)
            if task is not None and task.kind == TaskKind.SYS:
                scoped_out_sys.append(tid)
                del sess.tasks[tid]
        qa_task = sess.tasks["QA-FINAL"]
        upstream_mock_groups = sorted({
            r["group_id"] for r in packages
            if r["status"] == TotalPackageStatus.MERGED.value
            and (r.get("receipt") or {}).get("verification_mode") == "mock"
        })

        verify_root = self._verify_root(project_id, spec_version)
        verify_root.mkdir(parents=True, exist_ok=True)
        l2_error: Optional[Dict[str, Any]] = None
        deliverable_audit: Dict[str, Any] = {}
        release_evidence = None
        release_gate_error = None
        with TemporaryDirectory(prefix="total-qafinal-", dir=verify_root, ignore_cleanup_errors=True) as temp:
            checkout = Path(temp) / "wt"
            if not git.create_worktree(checkout, head_commit):
                raise IntegrationError(
                    ERR_WORKTREE_CREATE, "无法创建 QA-FINAL 隔离检出。", {"head_commit": head_commit}
                )
            try:
                self._emit_qa_final_progress(
                    {
                        "stage": "build_smoke",
                        "status": "running",
                        "label": "正在运行总工程构建与冒烟检查",
                    },
                    progress_cb=progress_cb,
                )
                bs_ok, bs_rec, bs_log = self._manager.run_build_and_smoke(
                    sess, target_dir=checkout, stage="QA_FINAL_REPORT",
                    target_id="QA-FINAL",
                    attempt=max(1, int(rework_generation or 0) + 1),
                    is_mock_mode=is_mock,
                    candidate_commit=head_commit, candidate_tree=head_tree_value,
                    integration_base=head_commit,
                    # QA-FINAL 是总工程全量验证：恒传 None，绝不按单组作用域跳过测试。
                    smoke_req_ids=None,
                )
                self._emit_qa_final_progress(
                    {
                        "stage": "release_gate",
                        "status": "running",
                        "label": "正在核验发布门禁与历史合流证据",
                    },
                    progress_cb=progress_cb,
                )
                if not is_mock:
                    release_contract_for_visual = None
                    try:
                        if context_error is not None:
                            raise context_error
                        engine = getattr(sess.tech_profile, "engine_plugin_id", None)
                        if not engine:
                            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "正式终检缺少引擎选择。",
                                                   {"reason": "release_engine_missing"})
                        contract, gate = self._release_gate(project_id, spec_version, git, head_commit, engine=engine)
                        release_contract_for_visual = contract
                        self._emit_qa_final_progress(
                            {
                                "stage": "real_entry",
                                "status": "running",
                                "label": "正在运行真实引擎入口试玩验收",
                            },
                            progress_cb=progress_cb,
                        )
                        entry, steps = _tm().run_release_entry(checkout, contract)
                        from .release_evidence import entry_verification_strength

                        release_evidence = {**gate, "engine": engine, "head_commit": head_commit,
                                            "head_tree": head_tree_value, "entry": entry,
                                            "entry_result": "PASS", "steps": steps,
                                            "verification_strength": entry_verification_strength(engine)}
                    except IntegrationError as exc:
                        release_gate_error = {"reason": exc.evidence.get("reason", exc.code),
                                              "detail": str(exc), "evidence": exc.evidence}
                    except Exception as exc:
                        release_gate_error = {"reason": "real_entry_failed", "detail": str(exc)}
                    if release_gate_error:
                        print(f"[qa-final] release_gate_error={str(release_gate_error)[:4000]}",
                              flush=True)
                    else:
                        try:
                            visual_report_data = self._collect_visual_report(
                                checkout,
                                bund,
                                getattr(sess.tech_profile, "engine_plugin_id", None),
                                verify_root / "visual_capture",
                                release_contract=release_contract_for_visual,
                            )
                        except Exception as exc:
                            visual_report_data = {
                                "schema_version": "visual_l1_report/v1",
                                "enabled": True,
                                "explicit_contract": False,
                                "captured": False,
                                "skip_reason": f"collect_error:{type(exc).__name__}:{exc}",
                                "passed": None,
                                "failed_checks": [],
                                "warnings": [str(exc)],
                            }
                        try:
                            pre_acc = self._acceptance_evidence(project_id, spec_version)
                            pre_legacy = bool(pre_acc and pre_acc.get("legacy_plan"))
                            visual_report_data = self._augment_visual_report_with_vlm(
                                visual_report_data,
                                project_id=project_id,
                                spec_version=spec_version,
                                qa_config=qa_config,
                                is_mock=is_mock,
                                legacy_plan=pre_legacy,
                                upstream_mock_groups=upstream_mock_groups,
                                progress_cb=progress_cb,
                            )
                        except Exception as exc:
                            if isinstance(visual_report_data, dict):
                                visual_report_data["visual_vlm_status"] = "NO_VERDICT_TRANSPORT"
                                visual_report_data["visual_vlm_review"] = {
                                    "schema_version": "visual_review/v1",
                                    "visual_vlm_status": "NO_VERDICT_TRANSPORT",
                                    "verdict": "NO_VERDICT",
                                    "summary": f"多模态视觉评审执行异常：{type(exc).__name__}: {exc}",
                                    "human_spot_check_recommended": True,
                                }
                        try:
                            visual_report_data = self._maybe_run_qa_final_visual_polish(
                                checkout,
                                visual_report_data,
                                project_id=project_id,
                                spec_version=spec_version,
                                engine=getattr(sess.tech_profile, "engine_plugin_id", None),
                                head_commit=head_commit,
                                head_tree=head_tree_value,
                                qa_config=qa_config,
                                release_contract=release_contract_for_visual,
                                output_dir=verify_root / "visual_polish",
                                progress_cb=progress_cb,
                            )
                        except Exception as exc:
                            if isinstance(visual_report_data, dict):
                                visual_report_data["visual_polish_status"] = "error"
                                visual_report_data["visual_polish_error"] = (
                                    f"{type(exc).__name__}: {exc}"
                                )
                        try:
                            head_tag = str(head_commit or "").strip()[:12] or "head"
                            tag_seed = (
                                f"r{int(rework_generation or 0)}_"
                                f"{head_tag}_"
                                f"{int(time.time() * 1000) % 1000000}"
                            )
                            visual_report_data = self._persist_visual_evidence_frames(
                                project_id,
                                visual_report_data,
                                tag=tag_seed,
                            )
                        except Exception as exc:
                            logger.warning(
                                "persist visual evidence frames failed [project=%s]: %s",
                                project_id,
                                exc,
                            )
                manifest = ArtifactManifest(task_id="QA-FINAL", attempt=1, files=[])
                self._emit_qa_final_progress(
                    {
                        "stage": "scenario_replay",
                        "status": "running",
                        "label": "正在运行全工程场景回放与 L1 终检",
                    },
                    progress_cb=progress_cb,
                )

                def _on_l1_progress(current: int, total: int, req_id: str) -> None:
                    self._emit_qa_final_progress(
                        {
                            "stage": "scenario_replay",
                            "status": "running",
                            "current": current,
                            "total": total,
                            "group_id": "",
                            "req_id": req_id,
                            "label": (
                                f"正在运行全工程场景回放与 L1 终检 "
                                f"({current}/{total}: {req_id})"
                            ),
                        },
                        progress_cb=progress_cb,
                    )

                l1_rep = _tm().run_level1_checks(
                    sess, bund, qa_task, manifest, checkout, [], is_mock_mode=is_mock,
                    progress_cb=_on_l1_progress,
                )
                reviewed_files = sorted(
                    p.relative_to(checkout).as_posix()
                    for p in checkout.rglob("*")
                    if p.is_file()
                    and p.relative_to(checkout).parts
                    and p.relative_to(checkout).parts[0] in ("game", "contracts")
                    and ".git" not in p.parts
                )
                if self.deliverable_auditor is not None:
                    self._emit_qa_final_progress(
                        {
                            "stage": "deliverable_audit",
                            "status": "running",
                            "label": "正在执行交付物合规审计",
                        },
                        progress_cb=progress_cb,
                    )
                    try:
                        deliverable_audit = dict(self.deliverable_auditor(sess, checkout) or {})
                    except Exception as exc:
                        deliverable_audit = {"passed": False, "errors": [f"auditor failed: {exc}"]}
                qa_ctx = _tm()._pack_context_safe(sess, bund, qa_task)
                if release_gate_error:
                    # F19: prerequisites failed before L2 QA could run.
                    # Record NO_VERDICT explicitly -- never fabricate an
                    # L2 QA FAIL / l2_qa_not_passed for a QA that did not
                    # execute.  Entry/gate detail rides in
                    # release_gate_error on the report and event.
                    l2_error = {
                        "error_code": "ERR_TOTAL_QA_PREREQUISITES",
                        "message": "终检前置证据校验失败，L2 QA 未执行（NO_VERDICT）。",
                        "details": release_gate_error,
                    }
                    logger.warning(
                        "QA-FINAL prerequisites failed, L2 QA not executed "
                        "[%s]: %s", project_id, release_gate_error)
                    l2_rep = Level2Report(
                        decision="SKIPPED",
                        reviewer_model=str((qa_config or {}).get("model") or "l2-qa"),
                        findings=[],
                        notes=("L2 QA 未执行：终检前置证据校验失败"
                               f"（{release_gate_error.get('reason')}）："
                               f"{release_gate_error.get('detail', '')}"),
                    )
                else:
                    self._emit_qa_final_progress(
                        {
                            "stage": "l2_qa",
                            "status": "running",
                            "label": "正在运行独立总 QA 模型终审（预计 1~3 分钟）",
                        },
                        progress_cb=progress_cb,
                    )
                    try:
                        l2_rep = _tm().run_level2_qa(
                            qa_task, qa_ctx, l1_rep, bund, checkout,
                            changed_files=reviewed_files, is_mock_mode=is_mock,
                            qa_config=qa_config or {},
                        )
                    except Exception as exc:
                        l2_error = {
                            "error_code": getattr(exc, "code", type(exc).__name__),
                            "message": getattr(exc, "message", str(exc)),
                            "details": getattr(exc, "details", {}) or {},
                        }
                        if _tm().is_qa_transport_error(l2_error):
                            # P0-4: transport failure is NO_VERDICT,
                            # retryable/resumable, not a product reject.
                            logger.warning(
                                "QA-FINAL L2 QA transport failed (NO_VERDICT) "
                                "[%s]: %s", project_id, l2_error["message"])
                            l2_rep = Level2Report(
                                decision="SKIPPED",
                                reviewer_model=str(
                                    (qa_config or {}).get("model") or "l2-qa"),
                                findings=[],
                                notes=(f"L2 QA 传输失败，未产生判定（NO_VERDICT，"
                                       f"可重试/续复验）：{l2_error['message']}"),
                            )
                        else:
                            logger.warning("QA-FINAL L2 QA failed [%s]: %s",
                                           project_id, l2_error["message"])
                            l2_rep = Level2Report(
                                decision="FAIL",
                                reviewer_model=str(
                                    (qa_config or {}).get("model") or "l2-qa"),
                                findings=[],
                                notes=f"L2 QA 模型调用失败：{l2_error['message']}",
                            )
            finally:
                git.remove_worktree(checkout)

        self._emit_qa_final_progress(
            {
                "stage": "finalizing",
                "status": "running",
                "label": "正在汇总终检报告与发布门结论",
            },
            progress_cb=progress_cb,
        )

        l2_mock = str(l2_rep.reviewer_model or "").lower().startswith("mock") or "mock" in str(
            l2_rep.reviewer_model or ""
        ).lower()
        verification_mode = "mock" if (is_mock or upstream_mock_groups or l2_mock) else "real"
        blocking: List[str] = []
        release_blockers: List[str] = []
        notes: List[str] = []
        if synthetic:
            notes.append("synthetic_context: session/bundle 缺失，终检使用合成最小上下文")
        if scoped_out_sys:
            notes.append(
                "qa_scope: 终检范围限于已合入总工程的 SYS，未合入 SYS 不在终检范围: "
                + ",".join(scoped_out_sys))

        def mark_mock_only(reason: str) -> None:
            # Mock evidence only bars release in mock mode; mixed into a real
            # run it blocks passed outright (legacy engine parity).
            if is_mock:
                release_blockers.append(reason)
            else:
                blocking.append(reason)

        acceptance_evidence = self._acceptance_evidence(project_id, spec_version)
        visual_report = visual_report_data
        if visual_report is not None:
            from se_contracts.visual_checks import should_block_qa_final_visual

            legacy_plan = bool(
                acceptance_evidence and acceptance_evidence.get("legacy_plan")
            )
            visual_report["legacy_plan"] = legacy_plan
            block_visual = should_block_qa_final_visual(
                visual_report,
                verification_mode=verification_mode,
                legacy_plan=legacy_plan,
            )
            visual_report["blocking_applied"] = bool(block_visual)
            failed_visual = [
                str(x) for x in (visual_report.get("failed_checks") or [])
            ]
            if block_visual:
                blocking.append(
                    "visual_l1_checks_failed:" + ",".join(failed_visual)
                )
            elif verification_mode == "real" and failed_visual:
                notes.append(
                    "visual_l1_recorded_only:" + ",".join(failed_visual)
                )
            vlm_gate = visual_report.get("visual_gate_decision")
            vlm_status = str(visual_report.get("visual_vlm_status") or "").strip().upper()
            if (
                verification_mode == "real"
                and not legacy_plan
                and visual_report.get("explicit_contract")
                and isinstance(vlm_gate, dict)
            ):
                if vlm_gate.get("blocking"):
                    vlm_reason = str(vlm_gate.get("reason") or "visual_vlm_p0_blocker")
                    if vlm_reason not in blocking:
                        blocking.append(vlm_reason)
                    visual_report["blocking_applied"] = True
                    if vlm_gate.get("disposition_required"):
                        notes.append(
                            f"visual_disposition_required: {vlm_reason}（已转人工裁决 WAITING_DISPOSITION）"
                        )
                elif vlm_status in ("NO_VERDICT_UNAVAILABLE", "NO_VERDICT_TRANSPORT"):
                    vlm_summary = str(
                        (visual_report.get("visual_vlm_review") or {}).get("summary") or ""
                    ).strip()
                    notes.append(
                        f"visual_vlm_no_verdict_human_spot_check: {vlm_summary or vlm_status}"
                    )
                elif vlm_gate.get("action") == "optional_polish":
                    notes.append("visual_vlm_p1_optional_polish")
            polish_status = str(
                visual_report.get("visual_polish_status") or ""
            ).strip().lower()
            if visual_report.get("visual_polish_accepted") or polish_status in ("passed", "accepted"):
                notes.append(
                    "visual_polish_accepted: rounds="
                    f"{visual_report.get('visual_polish_rounds_attempted')}"
                )
            elif polish_status and polish_status != "not_needed":
                polish_rollback = str(
                    visual_report.get("visual_polish_rollback_reason") or ""
                ).strip()
                notes.append(f"visual_polish_{polish_status}: {polish_rollback}".strip())
            if visual_report.get("visual_polish_disposition_required"):
                notes.append(
                    "visual_polish_disposition_required: WAITING_DISPOSITION"
                )
                if (
                    verification_mode == "real"
                    and not legacy_plan
                    and not any(
                        str(b).startswith(
                            ("visual_l1_checks_failed:", "visual_vlm_", "visual_polish_")
                        )
                        for b in blocking
                    )
                ):
                    blocking.append("visual_polish_disposition_required")
        if acceptance_evidence and not acceptance_evidence["legacy_plan"] \
                and not acceptance_evidence["acceptance_basis_valid"]:
            blocking.append("acceptance_basis_mismatch")
        elif acceptance_evidence and acceptance_evidence["legacy_plan"]:
            notes.append("legacy_published_plan: 发布计划无 acceptance_basis，"
                         "最终报告未绑定统一验收判据摘要")
        if not l1_rep.passed:
            blocking.append("l1_checks_failed")
            failed = [r for r in l1_rep.check_records if r.result not in ("PASS",)]
            print("[qa-final] l1_failed=" + str(
                [(r.check_id, r.result, str(getattr(r, 'detail', ''))[:300],
                  str(getattr(r, 'evidence', ''))[:500]) for r in failed])[:6000],
                flush=True)
        if release_gate_error:
            blocking.append(release_gate_error["reason"])
            blocking.append("qa_final_no_verdict")
            notes.append(
                "qa_final_no_verdict: 终检前置失败，L2 QA 未执行；"
                f"release_gate_error={release_gate_error}")
        if not bs_ok:
            blocking.append("build_smoke_failed")
        if l2_rep.decision != "PASS":
            if release_gate_error:
                pass  # F19: not executed != QA judged not-passed
            elif l2_error and _tm().is_qa_transport_error(l2_error):
                blocking.append("l2_qa_transport_failed")
                blocking.append("qa_final_no_verdict")
                notes.append(
                    "qa_final_no_verdict: L2 QA 传输失败（断连/超时/限流/5xx），"
                    "未产生判定；可重试/续复验，不打回生产者。")
            else:
                blocking.append("l2_qa_not_passed")
        if is_mock:
            release_blockers.append("mock_mode_not_release_eligible")
            notes.append("mock_mode_debug_verification: passed 仅为单元测试/调试替身证据，不可发布（release_eligible=False）")
            notes.append(
                "accept_policy: mock 报告最多停在 AWAITING_TOTAL_ACCEPTANCE，accept_total 必须拒绝"
                "（TOTAL_MOCK_NOT_RELEASABLE）；发布须真 API QA-FINAL 报告 passed 且 "
                "verification_mode=real 且 release_eligible=True。"
            )
        if upstream_mock_groups:
            mark_mock_only("upstream_mock_verification:" + ",".join(upstream_mock_groups[:4]))
        if any(rec.result == "NOT_RUN" for rec in l1_rep.check_records):
            blocking.append("l1_check_not_run")
        if l1_rep.manual_required:
            blocking.append(
                "l1_manual_required:" + ",".join(str(x) for x in l1_rep.manual_required[:3])
            )
        replay_blocking, replay_notes = _tm().scenario_replay_outcomes(l1_rep.check_records)
        notes.extend(replay_notes)
        for reason in replay_blocking:
            mark_mock_only(reason)
        if bs_rec.result != "PASS" or bs_rec.run_mode != "REAL":
            mark_mock_only(f"build_smoke_not_real:{bs_rec.result}/{bs_rec.run_mode}")
        if l2_mock:
            mark_mock_only("l2_qa_mock_reviewer")
        if not reviewed_files:
            blocking.append("l2_qa_reviewed_zero_files")
        if deliverable_audit and not deliverable_audit.get("passed", True):
            for err in deliverable_audit.get("errors") or ["deliverable_audit_failed"]:
                # Frozen convention: real blocks passed; mock only release.
                if verification_mode == "real":
                    blocking.append(f"deliverable:{err}")
                else:
                    release_blockers.append(f"deliverable:{err}")
        profile = sess.tech_profile
        engine_selection = {
            "engine_plugin_id": getattr(profile, "engine_plugin_id", None),
            "source": getattr(profile, "engine_selection_source", None),
            "reason": getattr(profile, "engine_selection_reason", None),
            "valid": bool(
                profile is not None
                and getattr(profile, "engine_plugin_id", None)
                and getattr(profile, "engine_selection_source", None)
                not in (None, "", "auto_builtin_fallback", "legacy_default")
                and (not deliverable_audit
                     or deliverable_audit.get("checks", {}).get("engine_plugin_registered") is True)
            ),
        }
        if not engine_selection["valid"]:
            if verification_mode == "real":
                blocking.append("engine_selection_not_traceable")
            else:
                release_blockers.append("engine_selection_not_traceable")

        passed = bool(l1_rep.passed and bs_ok and l2_rep.decision == "PASS" and not blocking)
        stale_reason: Optional[str] = None
        try:
            current_head = _tm().main_head(git)
            current_tree = _tm().head_tree(git, current_head)
            dirty = _tm().run_git(git, ["status", "--porcelain", "--untracked-files=all"])
        except IntegrationError:
            current_head, current_tree, dirty = None, None, "unknown"
        if current_head != head_commit or current_tree != head_tree_value or dirty:
            stale_reason = "main_changed_or_dirty_during_qa_final"
            if "main_changed_or_dirty_during_qa_final" not in blocking:
                blocking.append("main_changed_or_dirty_during_qa_final")
            passed = False
        release_blockers = list(dict.fromkeys([*blocking, *release_blockers]))
        release_eligible = bool(passed and verification_mode == "real" and not release_blockers)
        verdict_info = _tm().qa_final_verdict(
            passed=passed, blocking_reasons=blocking,
            release_gate_error=release_gate_error, l2_error=l2_error)
        if verdict_info["verdict"] == QA_VERDICT_NO_VERDICT:
            # NO_VERDICT never releases and never counts as QA rejection.
            release_eligible = False

        report = QaFinalReport(
            project_id=project_id,
            spec_version=spec_version,
            head_commit=head_commit,
            head_tree=head_tree_value,
            passed=passed,
            release_eligible=release_eligible,
            blocking_reasons=blocking,
            release_blockers=release_blockers,
            verification_notes=notes,
            verification_mode=verification_mode,  # type: ignore[arg-type]
            rework_generation=rework_generation,
            upstream_mock_groups=upstream_mock_groups,
            stale_reason=stale_reason,
            verified_at=_tm().utc_now_iso(),
            l1_report=l1_rep.model_dump(mode="json"),
            build_smoke=bs_rec.model_dump(mode="json"),
            build_smoke_log_path=bs_log,
            l2_report=l2_rep.model_dump(mode="json"),
            l2_reviewed_files_count=len(reviewed_files),
            deliverable_audit=deliverable_audit,
            engine_selection=engine_selection,
            visual_report=visual_report,
            triggered_by=triggered_by,
            synthetic_context=synthetic,
            scoped_out_sys_tasks=scoped_out_sys,
            release_evidence=release_evidence,
            release_gate_error=release_gate_error,
            # F19/P0-4 three-state verdict (extra fields, backward
            # compatible: passed/blocking_reasons keep legacy meaning).
            verdict=verdict_info["verdict"],
            verdict_reason=verdict_info["verdict_reason"],
            retryable=verdict_info["retryable"],
            l2_qa_executed=verdict_info["l2_qa_executed"],
            acceptance_evidence=acceptance_evidence,
            acceptance_basis_sha256=(acceptance_evidence or {}).get("acceptance_basis_sha256"),
            plan_sha256=(acceptance_evidence or {}).get("plan_sha256"),
            check_config_sha256=(acceptance_evidence or {}).get("check_config_sha256"),
            **({"check_version": acceptance_evidence["check_version"]}
               if acceptance_evidence and acceptance_evidence.get("check_version") else {}),
            **({"l2_error": l2_error} if l2_error else {}),
        )
        report_data = report.model_dump(mode="json")
        # INV-7：先追加不可变历史（旧列仍写最新一份保持既有 UI/API），再更新状态。
        self._record_qa_final_history(project_id, spec_version, report_data)
        if passed:
            next_state = TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report_data,
                state=next_state,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        elif verdict_info["verdict"] == QA_VERDICT_NO_VERDICT:
            # NO_VERDICT: QA produced no judgement, so producers are not
            # bounced and completion is retained -- run_qa_final can be
            # re-run directly (续复验) once prerequisites/transport heal.
            # The report still binds head+generation, so accept_total
            # cannot use it (passed=False, state != AWAITING).
            next_state = TotalIntegrationState.COLLECTING.value
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report_data,
                state=next_state,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        else:
            # Back to COLLECTING for rework; completion cleared so a revised
            # package set must re-complete (manifest auto re-triggers on merge,
            # declared mode needs a fresh declare_complete).
            next_state = TotalIntegrationState.COLLECTING.value
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report_data,
                completion=None,
                state=next_state,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        self._emit(
            project_id, spec_version, EVENT_QA_FINAL_COMPLETED,
            {"passed": passed, "release_eligible": release_eligible,
             "verdict": verdict_info["verdict"],
             "verdict_reason": verdict_info["verdict_reason"],
             "retryable": verdict_info["retryable"],
             "l2_qa_executed": verdict_info["l2_qa_executed"],
             "release_gate_error": release_gate_error,
             "l2_error": l2_error,
             "verification_mode": verification_mode, "head_commit": head_commit,
             "blocking_reasons": blocking, "release_blockers": release_blockers,
             "state": next_state,
             "triggered_by": triggered_by},
        )
        return report

    def _build_final_delivery(
        self, project_id: str, spec_version: str, *, release_tag: Optional[str] = None
    ) -> FinalDelivery:
        row = self.store.get_integration(project_id, spec_version) or {}
        head_commit, head_tree_value = self._sync_head(project_id, spec_version)
        manifest: Dict[str, Any] = {}
        manifest_path = self.repo_path(project_id, spec_version) / TOTAL_MANIFEST_FILENAME
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                manifest = {}
        report = None
        if isinstance(row.get("qa_final_report"), dict):
            try:
                report = QaFinalReport.model_validate(row["qa_final_report"])
            except Exception:
                report = None
        receipts = []
        for pkg in self.store.list_packages(project_id, spec_version):
            if pkg["status"] not in (
                TotalPackageStatus.MERGED.value, TotalPackageStatus.DIRTY.value
            ):
                continue
            receipt = pkg.get("receipt") or {}
            independent = receipt.get("release_receipt") or {}
            receipts.append(
                PackageReceiptIndexEntry(
                    group_id=pkg["group_id"],
                    package_sha256=pkg["package_sha256"],
                    candidate_id=pkg.get("candidate_id"),
                    status=TotalPackageStatus(pkg["status"]),
                    candidate_commit=pkg.get("candidate_commit"),
                    verification_mode=receipt.get("verification_mode"),
                    merged_at=receipt.get("merged_at"),
                    **({"release_receipt_sha256": independent["receipt_sha256"],
                        "release_receipt_origin": independent["origin"]} if independent else {}),
                )
            )
        commits = {(entry.group_id, entry.package_sha256): entry.candidate_commit
                   for entry in receipts}
        for package in manifest.get("packages") or []:
            commit = commits.get((package.get("group_id"), package.get("package_sha256")))
            if commit:
                package["candidate_commit"] = commit
        tree_archive_ref: Optional[str] = None
        tree_archive_sha256: Optional[str] = None
        if self.blob_store is not None and head_commit:
            repo_dir = self.repo_path(project_id, spec_version)
            if (repo_dir / ".git").exists():
                try:
                    tree_archive_ref, tree_archive_sha256 = _tm().pack_tree_archive(
                        repo_dir, head_commit, self.blob_store
                    )
                except Exception as exc:
                    raise IntegrationError(
                        ERR_TOTAL_QA_FINAL_NOT_PASSED,
                        f"最终交付归档打包失败：{exc}",
                        {"reason": "tree_archive_pack_failed"},
                    ) from exc
        return FinalDelivery(
            project_id=project_id,
            spec_version=spec_version,
            repo_path=str(self.repo_path(project_id, spec_version)),
            head_commit=head_commit,
            head_tree=head_tree_value,
            manifest=manifest if isinstance(manifest, dict) else {},
            qa_final_report=report,
            package_receipts=receipts,
            release_tag=release_tag,
            tree_archive_ref=tree_archive_ref,
            tree_archive_sha256=tree_archive_sha256,
        )

    def final_delivery(self, project_id: str, spec_version: str) -> Optional[FinalDelivery]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self.store.get_integration(project_id, spec_version)
            if not row:
                return None
            if row.get("state") == TotalIntegrationState.RELEASED.value and isinstance(
                row.get("final_delivery"), dict
            ):
                try:
                    return FinalDelivery.model_validate(row["final_delivery"])
                except Exception as exc:
                    logger.warning("Failed to validate persisted FinalDelivery [project=%s]: %s", project_id, exc)
            if row.get("state") == TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value:
                return self._build_final_delivery(project_id, spec_version)
            return None

    def accept_total(
        self, project_id: str, spec_version: str, *,
        approved_by: str, audit_id: Optional[str] = None,
    ) -> FinalDelivery:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self._ensure_integration(project_id, spec_version)
            if row.get("state") == TotalIntegrationState.RELEASED.value:
                stored = self.final_delivery(project_id, spec_version)
                if stored is not None:
                    return stored
            if row.get("state") != TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    "总工程不在待总验收状态（须先 QA-FINAL 通过）。",
                    {"state": row.get("state")},
                )
            report_data = row.get("qa_final_report")
            report = None
            if isinstance(report_data, dict):
                try:
                    report = QaFinalReport.model_validate(report_data)
                except Exception:
                    report = None
            head_commit, _tree = self._sync_head(project_id, spec_version)
            if report is None or not report.passed or report.head_commit != head_commit:
                raise IntegrationError(
                    ERR_TOTAL_QA_FINAL_NOT_PASSED,
                    "QA-FINAL 报告未通过或未绑定当前 head，不能总验收。",
                    {"report_head": report.head_commit if report else None,
                     "head_commit": head_commit,
                     "passed": report.passed if report else None},
                )
            generation = self._rework_generation(row)
            completion = row.get("completion") or {}
            if (report.rework_generation != generation
                    or int(completion.get("rework_generation") or 0) != generation):
                # Rework after QA-FINAL invalidates the old acceptance even
                # when the Git head never moved (fix412 item 6).
                raise IntegrationError(
                    ERR_TOTAL_QA_FINAL_NOT_PASSED,
                    "QA-FINAL 报告属于返工前的旧世代，不能总验收；"
                    "须在新世代重新完成并重跑 QA-FINAL。",
                    {"reason": "rework_generation_mismatch",
                     "report_rework_generation": report.rework_generation,
                     "completion_rework_generation": completion.get("rework_generation"),
                     "rework_generation": generation,
                     "head_commit": head_commit},
                )
            if report.verification_mode != "real" or report.upstream_mock_groups:
                # Mock evidence is a unit-test/debug double only: it parks at
                # AWAITING_TOTAL_ACCEPTANCE and can never RELEASE or tag.
                raise IntegrationError(
                    ERR_TOTAL_MOCK_NOT_RELEASABLE,
                    "mock QA-FINAL 证据不可发布，不能总验收；"
                    "须配置真实 total_qa 并以真 API 重跑 QA-FINAL"
                    "（verification_mode=real 且 release_eligible=True）后再 accept。",
                    {"verification_mode": report.verification_mode,
                     "release_eligible": report.release_eligible,
                     "release_blockers": report.release_blockers,
                     "upstream_mock_groups": report.upstream_mock_groups,
                     "state": row.get("state"), "head_commit": head_commit},
                )
            if not report.release_eligible or report.release_blockers:
                raise IntegrationError(
                    ERR_TOTAL_QA_FINAL_NOT_PASSED,
                    "真实模式 QA-FINAL 报告不可发布（release_eligible=False），不能总验收。",
                    {"release_blockers": report.release_blockers,
                     "verification_mode": report.verification_mode,
                     "release_eligible": report.release_eligible},
                )
            tag = release_tag_for(spec_version)
            git = self._git(project_id, spec_version)
            if _tm().clean_head(git) != head_commit or _tm().head_tree(git, head_commit) != report.head_tree:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "发布树已变化，必须重新终检。")
            evidence = (report.model_extra or {}).get("release_evidence") or {}
            if self.check_config_provider is not None:
                sess, bund, synthetic = self._qa_context(project_id, spec_version, None, None)
                self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
            contract, gate = self._release_gate(project_id, spec_version, git, head_commit,
                                                engine=evidence.get("engine"))
            try:
                _tm().verify_entry_evidence(contract, evidence, gate, head_commit, report.head_tree)
            except Exception:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "缺少当前发布树的真实入口通过证据。",
                                       {"reason": "real_entry_evidence_missing_or_stale"})
            if getattr(report, "acceptance_basis_sha256", None) != gate["acceptance_basis_sha256"]:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "终检报告的验收依据已变化。")
            # Never move an existing release tag: same target is a no-op,
            # a different target is a conflict for a human to resolve.
            ok, existing = git._run_git(["rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"])
            existing = existing.strip() if ok else ""
            if existing and head_commit and existing != head_commit:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    f"release tag {tag} 已存在且指向 {existing[:12]}，拒绝移动到 {head_commit[:12]}。",
                    {"release_tag": tag, "tag_commit": existing, "head_commit": head_commit},
                )
            delivery = self._build_final_delivery(
                project_id, spec_version, release_tag=tag
            )
            delivery_data = delivery.model_dump(mode="json")
            delivery_data["accepted_by"] = approved_by
            delivery_data["audit_id"] = audit_id
            delivery_data["accepted_at"] = _tm().utc_now_iso()
            delivery_data["release_receipt"] = {
                "plan_sha256": getattr(report, "plan_sha256", None),
                "acceptance_basis_sha256": getattr(report, "acceptance_basis_sha256", None),
                "rework_generation": generation,
                "head_commit": head_commit,
                "head_tree": report.head_tree,
                "release_tag": tag,
                "qa_final_sha256": stable_json_sha256(report.model_dump(mode="json")),
            }
            if delivery.head_commit != head_commit or delivery.head_tree != report.head_tree:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "发布记录与终检树不一致。")
            if self._release_contract(project_id, spec_version).identity != contract.identity:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营审批已变化，须重新终检。")
            if not existing:
                _tm().create_verified_tag(git, tag, head_commit)
            self.store.update_integration(
                project_id, spec_version,
                state=TotalIntegrationState.RELEASED.value,
                final_delivery=delivery_data,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_ACCEPTED,
                {"approved_by": approved_by, "audit_id": audit_id, "release_tag": tag,
                 "head_commit": head_commit,
                 "verification_mode": report.verification_mode,
                 "release_eligible": report.release_eligible},
            )
            return FinalDelivery.model_validate(delivery_data)

    def reject_total(
        self, project_id: str, spec_version: str, *,
        rejected_by: str, reason: str = "", audit_id: Optional[str] = None,
    ) -> IntegrationSnapshot:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self._ensure_integration(project_id, spec_version)
            if row.get("state") == TotalIntegrationState.RELEASED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    "总工程已 RELEASED，不能打回（改版请走新 spec_version）。", {},
                )
            generation = self._rework_generation(row) + 1
            # F19: retain the QA-FINAL report as an audit snapshot instead
            # of clearing it -- the failure root cause (incl.
            # release_gate_error / entry detail) must stay queryable after
            # reject.  Safety: state=REWORK + completion cleared + the
            # report's older rework_generation mean accept_total and
            # run_qa_final cannot reuse it; snapshot marks it stale.
            qa_snapshot = row.get("qa_final_report") \
                if isinstance(row.get("qa_final_report"), dict) else None
            self.store.update_integration(
                project_id, spec_version,
                completion=None, final_delivery=None,
                rework_generation=generation,
                state=TotalIntegrationState.REWORK.value,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_REJECTED,
                {"rejected_by": rejected_by, "reason": reason, "audit_id": audit_id,
                 "rework_generation": generation,
                 "qa_final_report_retained": qa_snapshot is not None,
                 "qa_final_verdict": (qa_snapshot or {}).get("verdict"),
                 "qa_final_blocking_reasons":
                     (qa_snapshot or {}).get("blocking_reasons"),
                 "release_gate_error": (qa_snapshot or {}).get("release_gate_error"),
                 "qa_final_report_sha256": (
                     stable_json_sha256(qa_snapshot) if qa_snapshot else None)},
            )
            return self._snapshot(project_id, spec_version)

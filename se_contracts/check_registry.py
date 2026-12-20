"""Orchestrator 27-item check registry loader, project check config builder, and evidence validator."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import yaml

from .hashing import stable_json_sha256
from .schemas import CheckEvidenceRecord, HandoffBundle, OrchestratorError, SessionState, TaskKind
from .write_scope import get_scenario_dir

CHECK_VERSION = "orch-check/1.0.0"
VALID_RESULTS = {"PASS", "FAIL", "NOT_RUN", "NOT_APPLICABLE"}
VALID_RUN_MODES = {"REAL", "MOCK", "NONE"}
REQUIRED_EVIDENCE_FIELDS = ("check_id", "target", "result", "evidence", "check_version", "run_mode")
MAX_CHARS_RE = re.compile(r"≤\s*(\d+)\s*字")


def load_check_registry(base_dir: Path, registry_rel: str = "docs/execution_checks.v1.yaml") -> Dict[str, Any]:
    """Load and validate the 27-item check registry YAML without modifying execution-layer files."""
    path = Path(registry_rel)
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    if not path.is_file():
        raise OrchestratorError("ERR_CHECK_REGISTRY_MISSING", f"未找到检查注册表: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != "execution-check-registry/v1":
        raise OrchestratorError("ERR_CHECK_REGISTRY_INVALID", "检查注册表 schema_version 必须是 execution-check-registry/v1。")
    checks = data.get("checks")
    if not isinstance(checks, list) or len(checks) != 27:
        raise OrchestratorError(
            "ERR_CHECK_REGISTRY_INVALID",
            f"检查注册表必须包含 27 项检查，实际为 {len(checks) if isinstance(checks, list) else 0} 项。",
        )
    return data


def validate_evidence_record(record: CheckEvidenceRecord | Dict[str, Any]) -> List[str]:
    """Validate one check record against execution_checks.v1.yaml evidence_contract."""
    raw = record.model_dump(mode="json") if isinstance(record, CheckEvidenceRecord) else record
    errors: List[str] = []
    if not isinstance(raw, dict):
        return ["检查证据记录必须是对象。"]
    for field in REQUIRED_EVIDENCE_FIELDS:
        if field not in raw:
            errors.append(f"缺少必填证据字段: {field}")
    check_id = raw.get("check_id")
    if not isinstance(check_id, str) or not check_id.strip():
        errors.append("check_id 必须为非空字符串。")
    target = raw.get("target")
    if not isinstance(target, dict) or not target:
        errors.append(f"{check_id}: target 必须为非空对象并绑定不可变目标。")
    result = raw.get("result")
    run_mode = raw.get("run_mode")
    if result not in VALID_RESULTS:
        errors.append(f"{check_id}: 无效 result={result}")
    if run_mode not in VALID_RUN_MODES:
        errors.append(f"{check_id}: 无效 run_mode={run_mode}")
    if result in ("NOT_RUN", "NOT_APPLICABLE") and run_mode != "NONE":
        errors.append(f"{check_id}: result={result} 时 run_mode 必须为 NONE，实际为 {run_mode}。")
    if result in ("PASS", "FAIL") and run_mode not in ("REAL", "MOCK"):
        errors.append(f"{check_id}: result={result} 时 run_mode 必须为 REAL 或 MOCK，实际为 {run_mode}。")
    if not isinstance(raw.get("evidence"), dict):
        errors.append(f"{check_id}: evidence 必须为对象。")
    if not isinstance(raw.get("check_version"), str) or not raw["check_version"].strip():
        errors.append(f"{check_id}: check_version 必须为非空字符串。")
    return errors


def is_production_pass(record: CheckEvidenceRecord | Dict[str, Any]) -> bool:
    raw = record.model_dump(mode="json") if isinstance(record, CheckEvidenceRecord) else record
    return raw.get("result") == "PASS" and raw.get("run_mode") == "REAL"


def _extract_project_thresholds(session: SessionState, bundle: HandoffBundle, checks_cfg: Dict[str, Any]) -> Dict[str, Any]:
    nar_limits: Dict[str, int] = {}
    for item in bundle.narrative_requirements.stage_deliverables:
        m = MAX_CHARS_RE.search(item.deliverable_spec)
        if m:
            nar_limits[item.req_id] = int(m.group(1))
    forbidden_lines = [
        f.get("line", "")
        for f in bundle.narrative_requirements.global_constraints.get("tone_samples", {}).get("forbidden_examples", [])
        if isinstance(f, dict) and f.get("line")
    ]
    palette = {
        str(k): str(v).upper()
        for k, v in bundle.art_requirements.global_constraints.get("color_palette", {}).items()
    }
    reuse_groups = {
        item.req_id: item.reuse_group
        for item in bundle.art_requirements.stage_deliverables
        if item.reuse_group
    }
    audio_targets: Dict[str, float] = {}
    for item in bundle.audio_requirements.stage_deliverables:
        m = re.search(r"(\d+(?:\.\d+)?)\s*s", item.deliverable_spec)
        if m:
            audio_targets[item.req_id] = float(m.group(1))

    return {
        "narrative": {
            "length_unit": "unicode_codepoints",
            "normalization": "nfc_lf",
            "max_chars_by_req": nar_limits,
            "forbidden_literals": forbidden_lines,
        },
        "art": {
            "allowed_formats": ["svg", "png", "jpg", "jpeg", "webp"],
            "palette_version": bundle.manifest.spec_version,
            "color_palette": palette,
            "bitmap_palette_policy": "EVIDENCE_ONLY",
            "vector_palette_policy": "BLOCK",
            "reuse_groups": reuse_groups,
        },
        "audio": {
            "allowed_formats": ["wav"],
            "duration_targets_sec": audio_targets,
            "duration_tolerance_sec": float(checks_cfg.get("audio_duration_tolerance_sec", 0.5)),
            "clip_peak_16bit_max": int(checks_cfg.get("audio_clip_peak_16bit", 32767)),
            "scan_scope": "full_duration_all_channels",
        },
        # XINTEG 是 L2 侧检查点、不进 L3 图：写域上限只记生产/联调任务，
        # 否则 L2/L3 两侧 session 任务集不同导致 check_config 摘要漂移。
        "write_scope_ceilings": {
            tid: list(task.writable_paths)
            for tid, task in sorted(session.tasks.items())
            if not tid.startswith("XINTEG-")
        },
    }


def _check_applicability(
    check_id: str,
    session: SessionState,
    bundle: HandoffBundle,
    thresholds: Dict[str, Any],
) -> Tuple[bool, str, Dict[str, Any]]:
    has_sys = bool(bundle.system_requirements.stage_deliverables)
    has_nar = bool(bundle.narrative_requirements.stage_deliverables)
    has_art = bool(bundle.art_requirements.stage_deliverables)
    has_aud = bool(bundle.audio_requirements.stage_deliverables)
    has_integ = any(t.kind == TaskKind.INTEG for t in session.tasks.values())

    if check_id in ("FILE.EXISTS", "FILE.HASH", "FILE.WRITE_SCOPE", "FILE.SCHEMA", "FILE.REF.EXISTS", "AC.EVIDENCE",
                    "TASK.REQUIRED.OUTPUTS", "MERGE.BINDINGS.CLOSED", "MERGE.SNAPSHOT.VALID", "VERIFY.EVIDENCE.COMPLETE"):
        return True, "通用产物、写域、合流与证据完整性必选检查", {}
    if check_id == "CONTRACT.ID.CLOSED":
        return bool(session.state_events), "项目已锁定 state_events 共享契约", {
            "contract_sha256": session.contract_sha256.get("state_events", ""),
            "namespaces": ["ST_", "EVT_", "IN_"],
        }
    if check_id == "NAR.TEXT.LENGTH":
        applicable = has_nar and bool(thresholds["narrative"]["max_chars_by_req"])
        return applicable, ("叙事规格声明了字数上限" if applicable else "当前规格未声明结构化字数上限"), thresholds["narrative"]
    if check_id == "NAR.TEXT.FORBIDDEN":
        applicable = has_nar and bool(thresholds["narrative"]["forbidden_literals"])
        return applicable, ("叙事上栏声明了禁用样张字面文本" if applicable else "当前规格未声明禁用字面文本"), {
            "forbidden_count": len(thresholds["narrative"]["forbidden_literals"]),
        }
    if check_id == "NAR.INDEX.COVERAGE":
        return has_nar, ("项目包含叙事需求表" if has_nar else "无叙事需求"), {}
    if check_id in ("ART.FORMAT", "ART.SIZE"):
        return has_art, ("项目包含美术资源需求" if has_art else "无美术需求"), {
            "allowed_formats": thresholds["art"]["allowed_formats"],
        }
    if check_id == "ART.PALETTE":
        applicable = has_art and bool(thresholds["art"]["color_palette"])
        return applicable, ("美术上栏声明了色板约束" if applicable else "未声明色板"), {
            "palette_version": thresholds["art"]["palette_version"],
            "color_count": len(thresholds["art"]["color_palette"]),
        }
    if check_id in ("ART.REUSE.DECLARED", "ART.REUSE.CONSISTENCY"):
        applicable = has_art and bool(thresholds["art"]["reuse_groups"])
        return applicable, ("美术资产声明了复用组" if applicable else "未声明美术复用组"), {
            "reuse_groups": thresholds["art"]["reuse_groups"],
        }
    if check_id in ("AUD.DECODE", "AUD.DURATION", "AUD.CLIP"):
        return has_aud, ("项目包含音频资源需求" if has_aud else "无音频需求"), thresholds["audio"]
    if check_id == "LANDING.SOURCE.PINNED":
        applicable = has_nar or has_art or has_aud
        return applicable, ("非程序内容件可声明 1:1 落地索引" if applicable else "纯程序项目无内容落地"), {}
    if check_id == "SYS.SCENARIO.REPLAY":
        return has_sys, ("项目包含系统需求并由独立 QA 编写场景" if has_sys else "无系统需求"), {
            "scenario_replay_cmd": session.tech_profile.runtime_harness.get("scenario_replay"),
        }
    if check_id == "INTEG.BUILD.SMOKE":
        return has_integ, ("模块集成候选需要按技术契约执行构建与冒烟并保存日志" if has_integ else "无模块联调节点"), {
            "build_cmd": session.tech_profile.runtime_harness.get("build"),
            "smoke_cmd": session.tech_profile.runtime_harness.get("smoke") or session.tech_profile.runtime_harness.get("unit_test"),
        }
    if check_id == "INTEG.SCENARIO.REPLAY":
        return has_integ and has_sys, "模块集成候选复跑模块关联 SYS 场景", {
            "scenario_replay_cmd": session.tech_profile.runtime_harness.get("scenario_replay"),
        }
    if check_id == "QA_FINAL.SCENARIO.REPLAY":
        return has_sys, "封版候选执行全项目适用 SYS 及跨模块场景回放", {
            "scenario_replay_cmd": session.tech_profile.runtime_harness.get("scenario_replay"),
        }
    return True, "默认适用", {}


def build_project_check_config(
    session: SessionState,
    bundle: HandoffBundle,
    config: Dict[str, Any],
    base_dir: Path,
) -> Dict[str, Any]:
    """Build the versioned 27-item project check & gate configuration required by Section I.3."""
    integ_cfg = config.get("execution_integration", {})
    checks_cfg = integ_cfg.get("checks", {})
    registry_rel = str(checks_cfg.get("registry_path", "docs/execution_checks.v1.yaml"))
    check_ver = str(checks_cfg.get("check_version", CHECK_VERSION))
    evidence_subdir = str(checks_cfg.get("evidence_archive_subdir", "evidence"))

    registry = load_check_registry(base_dir, registry_rel)
    thresholds = _extract_project_thresholds(session, bundle, checks_cfg)

    scenario_sources = []
    for sys_item in bundle.system_requirements.stage_deliverables:
        scen_dir = get_scenario_dir(sys_item.req_id)
        scenario_sources.append({
            "req_id": sys_item.req_id,
            "gdd_ref": sys_item.linked_gdd_ref,
            "scenario_dir": scen_dir,
            "scenario_index": f"{scen_dir}index.yaml",
            "ac_ids": [f"{sys_item.req_id}-AC{i}" for i in range(1, len(sys_item.acceptance_criteria) + 1)],
            "authored_by": "orchestrator_independent_qa",
        })

    harness = dict(session.tech_profile.runtime_harness)
    commands = {
        "build": harness.get("build"),
        "smoke": harness.get("smoke") or harness.get("unit_test"),
        "unit_test": harness.get("unit_test"),
        "scenario_replay": harness.get("scenario_replay"),
        "perf_probe": harness.get("perf_probe"),
        "save_load_roundtrip": harness.get("save_load_roundtrip"),
        "render_preview": harness.get("render_preview"),
    }

    evidence_root = f"{session.project_id}/{evidence_subdir}"
    evidence_archive = {
        "state_relative_root": evidence_root,
        "check_config_path": f"{evidence_root}/check_config_{session.spec_version}.json",
        "e7_candidate_archive": "execution.sqlite3 (execution_plans.dispatched.*.candidate)",
        "e8_receipt_dir": f"{evidence_root}/E8_RECEIPT/",
        "qa_final_report_dir": f"{evidence_root}/QA_FINAL_REPORT/",
        "build_smoke_logs_dir": f"{evidence_root}/logs/",
        "task_verify_reports_dir": f"{session.project_id}/reports/",
    }

    stage_governance = {
        "E8": {
            "executor": "orchestrator",
            "confirmation_point": "human_director (里程碑生效确认 + Git main 快进合入)",
            "cannot_replace": ["QA-FINAL", "G4"],
        },
        "INTEG": {
            "executor": "orchestrator (ROLE_TECH_LEAD / isolated worktree verifier)",
            "confirmation_point": "L1 + INTEG.BUILD.SMOKE + INTEG.SCENARIO.REPLAY + L2 QA",
            "cannot_replace": ["QA-FINAL", "G4"],
        },
        "QA-FINAL": {
            "executor": "orchestrator (independent ROLE_QA_INTEG)",
            "confirmation_point": "QA_FINAL_REPORT 归档（全项目回放覆盖矩阵 + 非功能检测 + 豁免清单）",
            "hard_veto": True,
        },
        "G4": {
            "executor": "human_director",
            "confirmation_point": "POST /api/projects/{project_id}/gates/G4/decision",
            "retains_release_sign_authority": True,
            "retains_reject_authority": True,
            "reject_preserves_git_history": True,
        },
    }

    items: List[Dict[str, Any]] = []
    for entry in registry["checks"]:
        cid = entry["id"]
        applicable, reason, check_thresholds = _check_applicability(cid, session, bundle, thresholds)
        items.append({
            "number": entry["number"],
            "id": cid,
            "level": entry["level"],
            "stages": list(entry["stages"]),
            "owner": entry["owner"],
            "failure_policy": entry["failure_policy"],
            "registry_status": entry["status"],
            "applicable": applicable,
            "applicability_reason": reason,
            "check_version": check_ver,
            "thresholds": check_thresholds,
            "evidence_fields": list(entry["evidence"]),
        })

    body = {
        "schema_version": "project_check_config/v1",
        "registry_schema_version": registry["schema_version"],
        "registry_version": registry["registry_version"],
        "registry_sha256": stable_json_sha256(registry),
        "project_id": session.project_id,
        "spec_version": session.spec_version,
        "canonical_sha256": session.canonical_sha256,
        "check_version": check_ver,
        "evidence_contract": registry["evidence_contract"],
        "stage_governance": stage_governance,
        "commands": commands,
        "scenario_sources": scenario_sources,
        "evidence_archive": evidence_archive,
        "thresholds": thresholds,
        "checks": items,
    }
    body["config_sha256"] = stable_json_sha256(body)
    return body

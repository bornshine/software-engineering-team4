"""Orchestrator 27-item check registry loader, project check config builder, and evidence validator."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import yaml

from .hashing import stable_json_sha256
from .numeric_grounding import NumericGroundingConfig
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
    palette_tokens = bundle.art_requirements.global_constraints.get("palette_tokens")
    if isinstance(palette_tokens, dict) and palette_tokens:
        for token_key, token_value in palette_tokens.items():
            palette.setdefault(f"token.{token_key}", str(token_value).upper())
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
        "art_state_struct_diff": {
            "min_struct_diff_score": float(
                checks_cfg.get("art_state_diff_min_score", ART_STATE_DIFF_MIN_SCORE)
            ),
        },
        "numeric_grounding": {
            "mode": NumericGroundingConfig.from_env(str(checks_cfg.get("numeric_grounding_mode") or "")).mode,
        },
        # XINTEG 是 L2 侧检查点、不进 L3 图：写域上限只记生产/联调任务，
        # 否则 L2/L3 两侧 session 任务集不同导致 check_config 摘要漂移。
        "write_scope_ceilings": {
            tid: list(task.writable_paths)
            for tid, task in sorted(session.tasks.items())
            if not tid.startswith("XINTEG-")
        },
    }


def canonicalize_harness_command(cmd: Any) -> Any:
    """规范化 harness 命令的等价 shell 前缀写法（2026-12-21 实证漂移）。

    L2 持久化 session 的旧模板 ``cd game || cd . && ...`` 与 L3 从 bundle
    重建 session 的新模板 ``{ cd game 2>/dev/null || cd .; } && ...`` 语义
    等价，但字符串进 check_config 哈希后两侧摘要漂移，总合流 receive 被
    check_config_drift 误拦。构建 check config 时统一为新模板写法。"""
    if not isinstance(cmd, str):
        return cmd
    text = cmd.strip()
    for old in ("cd game || cd . && ", "cd game 2>/dev/null || cd . && "):
        if text.startswith(old):
            return "{ cd game 2>/dev/null || cd .; } && " + text[len(old):]
    return cmd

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
    if check_id == ART_STATE_DIFF_CHECK_ID:
        return has_art, ("项目包含美术资源需求，同组不同 state 做结构差异量化" if has_art else "无美术需求"), dict(
            thresholds.get("art_state_struct_diff") or {}
        )
    if check_id == NUMERIC_GROUNDING_CHECK_ID:
        return has_sys, ("项目包含系统需求，场景/SYS 数值须接地" if has_sys else "无系统需求"), dict(
            thresholds.get("numeric_grounding") or {}
        )
    if check_id in ("AUD.DECODE", "AUD.DURATION", "AUD.CLIP"):
        return has_aud, ("项目包含音频资源需求" if has_aud else "无音频需求"), thresholds["audio"]
    if check_id == "LANDING.SOURCE.PINNED":
        applicable = has_nar or has_art or has_aud
        return applicable, ("非程序内容件可声明 1:1 落地索引" if applicable else "纯程序项目无内容落地"), {}
    if check_id == "SYS.SCENARIO.REPLAY":
        return has_sys, ("项目包含系统需求并由独立 QA 编写场景" if has_sys else "无系统需求"), {
            "scenario_replay_cmd": canonicalize_harness_command(session.tech_profile.runtime_harness.get("scenario_replay")),
        }
    if check_id == "INTEG.BUILD.SMOKE":
        return has_integ, ("模块集成候选需要按技术契约执行构建与冒烟并保存日志" if has_integ else "无模块联调节点"), {
            "build_cmd": canonicalize_harness_command(session.tech_profile.runtime_harness.get("build")),
            "smoke_cmd": canonicalize_harness_command(session.tech_profile.runtime_harness.get("smoke") or session.tech_profile.runtime_harness.get("unit_test")),
        }
    if check_id == "INTEG.SCENARIO.REPLAY":
        return has_integ and has_sys, "模块集成候选复跑模块关联 SYS 场景", {
            "scenario_replay_cmd": canonicalize_harness_command(session.tech_profile.runtime_harness.get("scenario_replay")),
        }
    if check_id == "QA_FINAL.SCENARIO.REPLAY":
        return has_sys, "封版候选执行全项目适用 SYS 及跨模块场景回放", {
            "scenario_replay_cmd": canonicalize_harness_command(session.tech_profile.runtime_harness.get("scenario_replay")),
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
        key: canonicalize_harness_command(value)
        for key, value in {
            "build": harness.get("build"),
            "smoke": harness.get("smoke") or harness.get("unit_test"),
            "unit_test": harness.get("unit_test"),
            "scenario_replay": harness.get("scenario_replay"),
            "perf_probe": harness.get("perf_probe"),
            "save_load_roundtrip": harness.get("save_load_roundtrip"),
            "render_preview": harness.get("render_preview"),
        }.items()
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


# ---------------------------------------------------------------------------
# 扩展检查注册（27 项 YAML 注册表之外的确定性量化门，2026-12-21 P0-1/P0-3）
#
# docs/execution_checks.v1.yaml 是冻结的 27 项注册表（load_check_registry 硬校验
# 27 项），新增量化门不改 YAML、不改计数，在此以扩展注册表登记 check_id、
# 适用条件与默认阈值；执行处在 se_contracts/level1.py，证据仍走同一
# CheckEvidenceRecord 六字段契约。阈值可经 checks 配置覆盖（见
# _extract_project_thresholds 的 art_state_struct_diff / numeric_grounding）。
# ---------------------------------------------------------------------------

ART_STATE_DIFF_CHECK_ID = "ART.STATE.STRUCT_DIFF"
NUMERIC_GROUNDING_CHECK_ID = "SYS.NUMERIC.GROUNDING"
SEAM_SYMBOL_CLOSURE_CHECK_ID = "SEAM.CONTRACT.SYMBOL_CLOSURE"
SEAM_BUILD_ENTRY_STATIC_CHECK_ID = "SEAM.BUILD_AND_ENTRY_STATIC"
SEAM_REPLAY_CROSS_MODULE_CHECK_ID = "SEAM.REPLAY.CROSS_MODULE"
SEAM_ASSET_INDEX_BINDING_CHECK_ID = "SEAM.ASSET.INDEX_BINDING"
NUMERIC_PROBE_AUDIO_DUCKING_ID = "AUD.DUCKING.LATENCY_MS"
NUMERIC_PROBE_FRAME_RATE_ID = "PERF.FRAME_RATE.FPS"
SEAM_CHECK_IDS = frozenset(
    {
        SEAM_SYMBOL_CLOSURE_CHECK_ID,
        SEAM_BUILD_ENTRY_STATIC_CHECK_ID,
        SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
        SEAM_ASSET_INDEX_BINDING_CHECK_ID,
    }
)
REGISTERED_NUMERIC_PROBES = frozenset(
    {
        NUMERIC_PROBE_AUDIO_DUCKING_ID,
        NUMERIC_PROBE_FRAME_RATE_ID,
    }
)
ART_STATE_DIFF_MIN_SCORE = 0.18


def is_registered_seam_check(check_id: str) -> bool:
    """Return True iff ``check_id`` is a registered seam check in EXTENDED_CHECKS."""
    return str(check_id or "") in SEAM_CHECK_IDS


def get_registered_numeric_probes() -> frozenset[str]:
    """Return the immutable set of registered deterministic numeric probe check IDs."""
    return REGISTERED_NUMERIC_PROBES


def is_registered_numeric_probe(check_id: str) -> bool:
    """Return True iff ``check_id`` is a registered numeric probe in EXTENDED_CHECKS."""
    return str(check_id or "") in REGISTERED_NUMERIC_PROBES


EXTENDED_CHECKS: Dict[str, Dict[str, Any]] = {
    ART_STATE_DIFF_CHECK_ID: {
        "level": "L1",
        "stages": ["ITEM_L1"],
        "owner": "deterministic",
        "failure_policy": "BLOCK",
        "description": "同复用组/同资产不同 state 的 SVG 结构差异度量化预检："
                       "同构仅改尺寸/仅改色判定不合格，先于 LLM QA 给量化分数与可执行反馈。",
        "thresholds": {"min_struct_diff_score": ART_STATE_DIFF_MIN_SCORE},
        "evidence": ["threshold", "pairs", "failures"],
    },
    NUMERIC_GROUNDING_CHECK_ID: {
        "level": "L1",
        "stages": ["ITEM_L1"],
        "owner": "deterministic",
        "failure_policy": "WARN_DEFAULT_FAIL_CONFIGURABLE",
        "description": "SYS 数值接地：场景/SYS 产物中的裸数值须能在 handoff/契约文本"
                       "数值注册表中找到出处；默认提示级，配置可升硬拒。",
        "thresholds": {"mode": "warn"},
        "evidence": ["mode", "registry_size", "scanned_count", "grounded_count", "findings"],
    },
    SEAM_SYMBOL_CLOSURE_CHECK_ID: {
        "level": "SEAM",
        "stages": ["SEAM_VERIFY"],
        "owner": "deterministic",
        "failure_policy": "BLOCK",
        "description": "跨模块合流树 ST_*/EVT_*/IN_* 契约符号闭合检查（复用 CONTRACT.ID.CLOSED）。",
        "thresholds": {},
        "evidence": ["contract_sha256", "checked_files", "unknown_ids", "contract_conflicts"],
    },
    SEAM_BUILD_ENTRY_STATIC_CHECK_ID: {
        "level": "SEAM",
        "stages": ["SEAM_VERIFY"],
        "owner": "deterministic",
        "failure_policy": "BLOCK",
        "description": "静态入口契约预检与构建冒烟复用（仅调用 check_*_entry_contract，不跑终局门）。",
        "thresholds": {},
        "evidence": ["engine", "build_smoke_source", "build_smoke_result", "entry_errors"],
    },
    SEAM_REPLAY_CROSS_MODULE_CHECK_ID: {
        "level": "SEAM",
        "stages": ["SEAM_VERIFY"],
        "owner": "deterministic",
        "failure_policy": "BLOCK",
        "description": "G2 冻结的 seam_scenario/v1 跨模块联合回放场景检查（A0b 启用）。",
        "thresholds": {},
        "evidence": ["scenario_digests", "failed_scenarios"],
    },
    SEAM_ASSET_INDEX_BINDING_CHECK_ID: {
        "level": "SEAM",
        "stages": ["SEAM_VERIFY"],
        "owner": "deterministic",
        "failure_policy": "BLOCK",
        "description": "跨工种叙事/美术/音频资产索引与 SYS 状态事件绑定存在性检查（A1 启用）。",
        "thresholds": {},
        "evidence": ["checked_indexes", "missing_refs"],
    },
    NUMERIC_PROBE_AUDIO_DUCKING_ID: {
        "level": "PROBE",
        "stages": ["ITEM_L1", "SEAM_VERIFY"],
        "owner": "deterministic",
        "failure_policy": "METRIC",
        "description": "音频闪避/压低延迟毫秒数数值探针（输出 evidence.measured_value，单位 ms）。",
        "thresholds": {"unit": "ms", "value_field": "evidence.measured_value"},
        "evidence": ["measured_value", "unit"],
    },
    NUMERIC_PROBE_FRAME_RATE_ID: {
        "level": "PROBE",
        "stages": ["ITEM_L1", "SEAM_VERIFY"],
        "owner": "deterministic",
        "failure_policy": "METRIC",
        "description": "常规场景帧率数值探针（输出 evidence.measured_value，单位 fps）。",
        "thresholds": {"unit": "fps", "value_field": "evidence.measured_value"},
        "evidence": ["measured_value", "unit"],
    },
}


# --- SVG 结构差异量化（纯 Python，零模型调用） -------------------------------
#
# 归一化口径（防作弊）：
# - 坐标空间取 viewBox（无则 width/height），几何数值按坐标空间归一，
#   因此整体等比缩放（仅改尺寸）归一后完全一致，差异度为 0；
# - fill/stroke 等颜色属性与 opacity 不进签名，仅改色差异度为 0；
# - title/desc/metadata/style 元素与 id/class/data-* 属性不进签名，
#   改标签文字/改 id 不能冒充状态差异；
# - 元素集合、归一几何、属性结构三路多重集距离加权得 0~1 分数。

import math as _math
import xml.etree.ElementTree as _ET
from collections import Counter as _Counter

_SVG_IGNORED_TAGS = {"title", "desc", "metadata", "style", "defs"}
_SVG_BODY_TAGS = {"circle", "ellipse", "rect", "polygon", "path", "polyline"}
_PAIRED_OBJECT_STATE_SETS = (
    frozenset({"on", "off"}),
    frozenset({"open", "closed"}),
    frozenset({"locked", "unlocked"}),
    frozenset({"idle", "hover", "pressed", "disabled", "damaged"}),
    frozenset({"empty", "half", "full", "charging"}),
)
_SVG_COLOR_ATTRS = {"fill", "stroke", "color", "stop-color", "flood-color", "lighting-color"}
_SVG_APPEARANCE_ATTRS = _SVG_COLOR_ATTRS | {
    "opacity", "fill-opacity", "stroke-opacity", "fill-rule", "clip-rule",
}
_SVG_IGNORED_ATTRS = {"id", "class", "style", "href", "xlink:href"}
_SVG_X_ATTRS = {"x", "cx", "x1", "x2", "width", "rx", "fx"}
_SVG_Y_ATTRS = {"y", "cy", "y1", "y2", "height", "ry", "fy"}
_SVG_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")


def _svg_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _svg_coord_space(root: Any) -> Tuple[float, float]:
    vb = str(root.get("viewBox") or "").replace(",", " ").split()
    if len(vb) == 4:
        try:
            w, h = float(vb[2]), float(vb[3])
            if w > 0 and h > 0:
                return w, h
        except ValueError:
            pass
    def _dim(name: str) -> float:
        m = _SVG_NUM_RE.search(str(root.get(name) or ""))
        return float(m.group(0)) if m and float(m.group(0)) > 0 else 100.0
    return _dim("width"), _dim("height")


def _svg_normalize_value(attr: str, value: str, cw: float, ch: float) -> str:
    nums = [float(n) for n in _SVG_NUM_RE.findall(value)]
    if not nums:
        return value.strip().lower()
    if attr == "points":
        norm = [round(n / (cw if i % 2 == 0 else ch), 4) for i, n in enumerate(nums)]
    elif attr in _SVG_X_ATTRS:
        norm = [round(n / cw, 4) for n in nums]
    elif attr in _SVG_Y_ATTRS:
        norm = [round(n / ch, 4) for n in nums]
    elif attr in ("r", "stroke-width", "stroke-dasharray", "stroke-dashoffset"):
        norm = [round(n / max(1.0, min(cw, ch)), 4) for n in nums]
    elif attr == "d":
        cmds = "".join(re.findall(r"[A-Za-z]", value))
        norm = [round(n / max(cw, ch), 4) for n in nums]
        return f"{cmds}:{'/'.join(str(n) for n in norm)}"
    elif attr == "transform":
        funcs = re.findall(r"([A-Za-z]+)\s*\(", value)
        norm = [round(n, 4) for n in nums]
        return f"{','.join(funcs)}:{'/'.join(str(n) for n in norm)}"
    else:
        norm = [round(n, 4) for n in nums]
    return "/".join(str(n) for n in norm)


def _svg_num_first(raw: Any, default: float = 0.0) -> float:
    m = _SVG_NUM_RE.search(str(raw or ""))
    return float(m.group(0)) if m else default


def _svg_body_descriptor(tag: str, kept: Dict[str, str], cw: float, ch: float) -> Optional[Dict[str, Any]]:
    """提取 SVG 主体图元的归一化几何描述（中心点与包络尺寸），用于多态主体轮廓连续性守恒检测。"""
    if tag not in _SVG_BODY_TAGS or cw <= 0 or ch <= 0:
        return None
    if tag == "circle":
        cx = _svg_num_first(kept.get("cx"), cw * 0.5) / cw
        cy = _svg_num_first(kept.get("cy"), ch * 0.5) / ch
        r = _svg_num_first(kept.get("r"), 0.0)
        if r <= 0:
            return None
        return {"tag": "circle", "family": "round", "cx": cx, "cy": cy, "w": (2.0 * r) / cw, "h": (2.0 * r) / ch}
    if tag == "ellipse":
        cx = _svg_num_first(kept.get("cx"), cw * 0.5) / cw
        cy = _svg_num_first(kept.get("cy"), ch * 0.5) / ch
        rx = _svg_num_first(kept.get("rx"), 0.0)
        ry = _svg_num_first(kept.get("ry"), 0.0)
        if rx <= 0 or ry <= 0:
            return None
        return {"tag": "ellipse", "family": "round", "cx": cx, "cy": cy, "w": (2.0 * rx) / cw, "h": (2.0 * ry) / ch}
    if tag == "rect":
        x = _svg_num_first(kept.get("x"), 0.0)
        y = _svg_num_first(kept.get("y"), 0.0)
        w = _svg_num_first(kept.get("width"), 0.0)
        h = _svg_num_first(kept.get("height"), 0.0)
        if w <= 0 or h <= 0:
            return None
        return {"tag": "rect", "family": "box", "cx": (x + w * 0.5) / cw, "cy": (y + h * 0.5) / ch, "w": w / cw, "h": h / ch}
    if tag in ("polygon", "polyline"):
        nums = [float(n) for n in _SVG_NUM_RE.findall(str(kept.get("points") or ""))]
        if len(nums) < 4:
            return None
        xs = nums[0::2]
        ys = nums[1::2]
        if not xs or not ys:
            return None
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        return {
            "tag": tag,
            "family": "poly",
            "cx": ((min_x + max_x) * 0.5) / cw,
            "cy": ((min_y + max_y) * 0.5) / ch,
            "w": max(0.0, max_x - min_x) / cw,
            "h": max(0.0, max_y - min_y) / ch,
        }
    if tag == "path":
        nums = [float(n) for n in _SVG_NUM_RE.findall(str(kept.get("d") or ""))]
        if len(nums) >= 2:
            xs = nums[0::2]
            ys = nums[1::2]
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
            return {
                "tag": "path",
                "family": "path",
                "cx": ((min_x + max_x) * 0.5) / cw,
                "cy": ((min_y + max_y) * 0.5) / ch,
                "w": max(0.01, max_x - min_x) / cw,
                "h": max(0.01, max_y - min_y) / ch,
            }
        return {"tag": "path", "family": "path", "cx": 0.5, "cy": 0.5, "w": 0.5, "h": 0.5}
    return None


def _is_paired_object_state(sa: str, sb: str) -> bool:
    pair = {str(sa or "").strip().lower(), str(sb or "").strip().lower()}
    if len(pair) != 2:
        return False
    return any(pair <= grp for grp in _PAIRED_OBJECT_STATE_SETS)


def evaluate_base_silhouette_continuity(sig_a: Dict[str, Any], sig_b: Dict[str, Any]) -> Dict[str, Any]:
    """检测同物理对象两态是否共享基底轮廓（拦截如灰圆变红绿光束的物体身份断裂）。"""
    bodies_a = list(sig_a.get("bodies") or [])
    bodies_b = list(sig_b.get("bodies") or [])
    if not bodies_a or not bodies_b:
        return {"consistent": True, "shared_anchors": 0, "reason": "无可比主体图元"}
    shared = 0
    for ba in bodies_a:
        for bb in bodies_b:
            if ba["family"] != bb["family"]:
                continue
            center_shift = _math.hypot(ba["cx"] - bb["cx"], ba["cy"] - bb["cy"])
            w_ratio = min(ba["w"], bb["w"]) / max(ba["w"], bb["w"], 1e-6)
            h_ratio = min(ba["h"], bb["h"]) / max(ba["h"], bb["h"], 1e-6)
            if center_shift <= 0.18 and w_ratio >= 0.45 and h_ratio >= 0.45:
                shared += 1
                break
    consistent = shared > 0
    return {
        "consistent": consistent,
        "shared_anchors": shared,
        "body_counts": [len(bodies_a), len(bodies_b)],
        "reason": (
            f"共享 {shared} 处主体几何轮廓锚点，形体连续。"
            if consistent
            else "两态主体轮廓断裂（无共享核心主体图元/锚点位置与形状类型完全割裂，疑似变成无关物体）。"
        ),
    }


def parse_svg_structure(svg_text: str) -> Optional[Dict[str, Any]]:
    """解析 SVG 为结构签名；解析失败返回 None。"""
    try:
        root = _ET.fromstring(svg_text.encode("utf-8") if isinstance(svg_text, str) else svg_text)
    except Exception:
        return None
    if _svg_local(root.tag) != "svg":
        return None
    cw, ch = _svg_coord_space(root)
    elements: _Counter = _Counter()
    geometry: _Counter = _Counter()
    attr_structure: _Counter = _Counter()
    bodies: List[Dict[str, Any]] = []
    for el in root.iter():
        tag = _svg_local(el.tag)
        if not tag or tag == "svg" or tag in _SVG_IGNORED_TAGS:
            continue
        elements[tag] += 1
        kept = {
            k.rsplit("}", 1)[-1].lower(): v
            for k, v in el.attrib.items()
            if k.rsplit("}", 1)[-1].lower() not in _SVG_IGNORED_ATTRS
            and not k.rsplit("}", 1)[-1].lower().startswith("data-")
        }
        geom = tuple(sorted(
            (k, _svg_normalize_value(k, str(v), cw, ch))
            for k, v in kept.items()
            if k not in _SVG_APPEARANCE_ATTRS
        ))
        # 属性结构同样排除颜色/opacity：仅改色（含增删 opacity）差异度须为 0
        attr_structure[(tag, tuple(k for k, _ in geom))] += 1
        geometry[(tag, geom)] += 1
        body_desc = _svg_body_descriptor(tag, kept, cw, ch)
        if body_desc is not None:
            bodies.append(body_desc)
    return {
        "elements": elements,
        "geometry": geometry,
        "attr_structure": attr_structure,
        "element_count": int(sum(elements.values())),
        "bodies": bodies,
    }


def _counter_distance(a: _Counter, b: _Counter) -> float:
    total = sum((a | b).values())
    if total == 0:
        return 0.0
    return 1.0 - sum((a & b).values()) / total


def svg_structural_diff(
    svg_a: str,
    svg_b: str,
    *,
    min_score: float = ART_STATE_DIFF_MIN_SCORE,
    check_silhouette: bool = False,
) -> Dict[str, Any]:
    """两件 SVG 的结构差异度（0=同构，1=完全不同）、基底轮廓连续性与可执行反馈。"""
    sig_a = parse_svg_structure(svg_a)
    sig_b = parse_svg_structure(svg_b)
    if sig_a is None or sig_b is None:
        return {
            "score": 0.0, "passed": False, "min_score": min_score,
            "element_distance": 0.0, "geometry_distance": 0.0, "attr_distance": 0.0,
            "silhouette_consistent": False,
            "feedback": "SVG 无法解析为合法 XML，无法做结构差异预检；先修复 SVG 语法。",
        }
    elem_d = _counter_distance(sig_a["elements"], sig_b["elements"])
    geom_d = _counter_distance(sig_a["geometry"], sig_b["geometry"])
    attr_d = _counter_distance(sig_a["attr_structure"], sig_b["attr_structure"])
    score = round(0.45 * elem_d + 0.40 * geom_d + 0.15 * attr_d, 4)
    sil = evaluate_base_silhouette_continuity(sig_a, sig_b)
    diff_passed = score >= min_score
    sil_ok = (not check_silhouette) or bool(sil["consistent"])
    passed = diff_passed and sil_ok
    if not diff_passed:
        if score == 0.0:
            feedback = (
                "结构差异度 0.00：两状态同构（仅改尺寸/仅改色/仅改标签不计差异）。"
                "请保留主体轮廓，在该状态增加/删减发光环、放射短线、高光、刻度或虚线框等状态专属视觉标记后再提交。"
            )
        else:
            feedback = (
                f"结构差异度 {score:.2f} < 阈值 {min_score:.2f}"
                f"（元素距离 {elem_d:.2f} / 几何距离 {geom_d:.2f} / 属性距离 {attr_d:.2f}）："
                "差异太小，玩家难以分辨状态。请保留主体轮廓，在该状态增加/删减发光环、高光、刻度或虚线框等状态专属视觉标记，"
                "不要只挪动单个元素或只改颜色/尺寸。"
            )
    elif not sil_ok:
        feedback = (
            f"主体轮廓断裂（结构差异度 {score:.2f}，共享主体锚点 {sil['shared_anchors']}）："
            "同物理对象两态变成完全无关的物体形状（例如圆形变成光束）。"
            "请保留相同的主体几何轮廓与中心锚点，仅通过增减发光环、高光、放射短线或状态指示标记区分两态。"
        )
    else:
        feedback = f"结构差异度 {score:.2f} ≥ 阈值 {min_score:.2f}，状态可辨且主体轮廓连续。"
    return {
        "score": score, "passed": passed, "min_score": min_score,
        "element_distance": round(elem_d, 4),
        "geometry_distance": round(geom_d, 4),
        "attr_distance": round(attr_d, 4),
        "element_counts": [sig_a["element_count"], sig_b["element_count"]],
        "silhouette_consistent": bool(sil["consistent"]),
        "silhouette_shared_anchors": int(sil["shared_anchors"]),
        "feedback": feedback,
    }


def evaluate_art_state_pairs(
    items: List[Dict[str, Any]],
    *,
    min_score: float = ART_STATE_DIFF_MIN_SCORE,
    check_silhouette: bool = True,
) -> Dict[str, Any]:
    """对同组不同 state 的 SVG 逐对量化（含同物体成对态的基底轮廓守恒检查）。

    items 每项: {asset_id, state, file, svg_text, group}。group 缺省同组；
    state 缺失或相同的一对不比较（计 skipped），无可比对时 applicable=False。
    """
    pairs: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []
    skipped = 0
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            if str(a.get("group") or "") != str(b.get("group") or ""):
                continue
            sa = str(a.get("state") or "").strip().lower()
            sb = str(b.get("state") or "").strip().lower()
            if not sa or not sb or sa == sb:
                skipped += 1
                continue
            enforce_sil = check_silhouette and _is_paired_object_state(sa, sb)
            diff = svg_structural_diff(
                str(a.get("svg_text") or ""),
                str(b.get("svg_text") or ""),
                min_score=min_score,
                check_silhouette=enforce_sil,
            )
            pair = {
                "asset_ids": [str(a.get("asset_id") or ""), str(b.get("asset_id") or "")],
                "states": [sa, sb],
                "files": [str(a.get("file") or ""), str(b.get("file") or "")],
                "silhouette_checked": enforce_sil,
                **diff,
            }
            pairs.append(pair)
            if not diff["passed"]:
                failures.append(pair)
    return {
        "applicable": bool(pairs),
        "passed": not failures,
        "threshold": min_score,
        "pairs": pairs,
        "failures": failures,
        "skipped_pairs": skipped,
    }

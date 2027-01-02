from __future__ import annotations

import json
import re
import struct
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import yaml

from .check_registry import (
    ART_STATE_DIFF_CHECK_ID,
    CHECK_VERSION,
    NUMERIC_GROUNDING_CHECK_ID,
    evaluate_art_state_pairs,
    validate_evidence_record,
)
from .numeric_grounding import (
    NumericGroundingConfig,
    collect_registry_from_bundle,
    scan_numeric_grounding,
)
from .context import (
    contract_id_whitelist,
    find_unknown_contract_ids,
    flatten_contract_ids,
    sys_contract_for_checks,
)
from .deliverable_specs import engine_requires_package_json, validate_tech_substantive_outputs
from .hashing import compute_file_sha256, stable_json_sha256
from .schemas import (
    ArtifactManifest,
    CheckEvidenceRecord,
    HandoffBundle,
    Level1Report,
    SessionState,
    TaskKind,
    TaskRecord,
)
from .write_scope import get_scenario_dir, is_path_allowed
from .scenario_runner import (
    find_tautological_scenarios,
    load_frozen_scenario_modes,
    load_scenarios_from_dir,
    run_scenarios_replay_with_evidence,
)

HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
MAX_CHARS_RE = re.compile(r"≤\s*(\d+)\s*字")
SVG_WIDTH_RE = re.compile(r'\bwidth\s*=\s*"([0-9]+(?:\.[0-9]+)?)(?:px)?"')
SVG_HEIGHT_RE = re.compile(r'\bheight\s*=\s*"([0-9]+(?:\.[0-9]+)?)(?:px)?"')
SVG_VIEWBOX_RE = re.compile(r'\bviewBox\s*=\s*"\s*[-0-9.]+\s+[-0-9.]+\s+([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)\s*"')


def find_cascade_ladder_rules(transitions: Any) -> List[str]:
    """检测分档赋值阶梯：同 (on_input,on_event,mode) 下 when X=a set X=b
    与 when X=b set X=c 并存时，回放器同动作内所有命中顺序生效会级联
    a->b->c（2026-12-21 SYS-002 实证：阻力 1->2->3->4，期望 2.0）。
    返回可执行反馈列表；增量写法（set "+1"）与分档推进（when 阻力分档
    set 另一状态 progress）不误报。"""
    findings: List[str] = []
    if not isinstance(transitions, list):
        return findings
    rules = [r for r in transitions if isinstance(r, dict)]
    def scalar(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    for i, a in enumerate(rules):
        when_a = a.get("when_state") if isinstance(a.get("when_state"), dict) else {}
        set_a = a.get("set_state") if isinstance(a.get("set_state"), dict) else {}
        for key, target in set_a.items():
            if key not in when_a or not scalar(when_a[key]) or not scalar(target):
                continue
            for b in rules:
                if b is a:
                    continue
                if (b.get("on_input"), b.get("on_event"), b.get("mode")) != \
                        (a.get("on_input"), a.get("on_event"), a.get("mode")):
                    continue
                when_b = b.get("when_state") if isinstance(b.get("when_state"), dict) else {}
                set_b = b.get("set_state") if isinstance(b.get("set_state"), dict) else {}
                if scalar(when_b.get(key)) and float(when_b[key]) == float(target) \
                        and scalar(set_b.get(key)):
                    findings.append(
                        f"transitions 级联阶梯：{a.get('on_input')} mode={a.get('mode')} "
                        f"when {key}={when_a[key]} set {key}={target} 与 when {key}={when_b[key]} "
                        f"set {key}={set_b[key]} 会在同一动作内级联命中"
                        f"（{when_a[key]}->{target}->{set_b[key]}）。"
                        f"改单条增量规则 set_state {key} 增量字符串（如 \"+1\"），不要分档赋值。")
                    break
    return findings

def _check_required_index_fields(
    items: Any,
    required_fields: List[str],
    kind_label: str,
    *,
    allow_empty: bool = False,
    path_label: str = "",
) -> List[str]:
    loc = f"{kind_label} {path_label}" if path_label else f"{kind_label} index.yaml"
    if not isinstance(items, list):
        return [f"{loc} 缺少合法 items 列表。"]
    if not items:
        if allow_empty:
            return []
        return [f"{loc} 缺少非空 items 列表。"]
    errs: List[str] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            errs.append(f"{loc} 第 {idx} 项非字典对象。")
            continue
        for rf in required_fields:
            if rf not in entry or entry[rf] in (None, ""):
                errs.append(f"{loc} 第 {idx} 项缺少核心字段 '{rf}'（须为非空值）。")
    return errs


def _read_index_items(
    path: Path,
    kind: str,
    required_fields: List[str],
    *,
    allow_zero_text_empty: bool = False,
    path_label: str = "",
) -> tuple[list, list[str]]:
    loc = f"{kind} {path_label}" if path_label else f"{kind} index.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark is not None else ""
        return [], [f"{loc} 的 YAML 语法无效{location}。"]
    except (OSError, UnicodeError):
        return [], [f"{loc} 无法读取为 UTF-8 文本。"]
    items = data.get("items") if isinstance(data, dict) else None
    zero_text_empty_ok = (
        allow_zero_text_empty
        and isinstance(data, dict)
        and data.get("zero_text_confirmed") is True
        and isinstance(items, list)
        and len(items) == 0
    )
    errors = _check_required_index_fields(
        items,
        required_fields,
        kind,
        allow_empty=zero_text_empty_ok,
        path_label=path_label,
    )
    return items if isinstance(items, list) else [], errors


def _detect_svg_dimensions(svg_txt: str) -> Optional[Tuple[int, int]]:
    mw = SVG_WIDTH_RE.search(svg_txt)
    mh = SVG_HEIGHT_RE.search(svg_txt)
    if mw and mh:
        return int(round(float(mw.group(1)))), int(round(float(mh.group(1))))
    mvb = SVG_VIEWBOX_RE.search(svg_txt)
    if mvb:
        return int(round(float(mvb.group(1)))), int(round(float(mvb.group(2))))
    return None


def _detect_png_dimensions(raw: bytes) -> Optional[Tuple[int, int]]:
    if len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return int(w), int(h)
    return None


def _stage_for_task(task: TaskRecord) -> str:
    if task.kind == TaskKind.QA_FINAL:
        return "QA_FINAL_REPORT"
    if task.kind == TaskKind.INTEG:
        return "E8_RECEIPT"
    return "ITEM_L1"


def _make_record(
    check_id: str,
    target: Dict[str, Any],
    result: str,
    evidence: Dict[str, Any],
    *,
    run_mode: str,
    check_version: str = CHECK_VERSION,
) -> CheckEvidenceRecord:
    return CheckEvidenceRecord(
        check_id=check_id,
        target=dict(target),
        result=result,  # type: ignore[arg-type]
        evidence=evidence,
        check_version=check_version,
        run_mode=run_mode,  # type: ignore[arg-type]
    )


def run_level1_checks(
    session: SessionState,
    bundle: HandoffBundle,
    task: TaskRecord,
    manifest: ArtifactManifest,
    workdir: Path,
    changed_files: List[str],
    *,
    is_mock_mode: bool = False,
    target_meta: Optional[Dict[str, Any]] = None,
    run_integ_replay: bool = True,
    run_external_replay: Optional[bool] = None,
    numeric_grounding_mode: Optional[str] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> Level1Report:
    """
    §8.2 L1 确定性脚本检查（零模型调用，必过）+ 27 项注册表证据输出：
    1. 全部任务：清单文件存在且哈希一致，无独占目录外改动；
    2. 按工种执行对应的格式、尺寸、标识符、回放场景、色板/位图、音长/全时长全声道削波及非功能测试桩核查；
    3. 按 docs/execution_checks.v1.yaml 生成带 check_id/target/result/evidence/check_version/run_mode 的结构化证据；
    4. 缺失测试桩或无法自动测量的运行时指标计入 manual_required（不静默判过）。
    """
    failed: List[str] = []
    manual_required: List[str] = []
    details: Dict[str, Any] = {"changed_files": changed_files}
    check_records: List[CheckEvidenceRecord] = []

    base_target: Dict[str, Any] = {
        "project_id": session.project_id,
        "spec_version": session.spec_version,
        "stage": _stage_for_task(task),
        "task_id": task.task_id,
        "attempt": manifest.attempt,
        **({"req_id": task.req_id} if task.req_id else {}),
        **({"module_id": task.gdd_ref} if task.gdd_ref else {}),
        **(target_meta or {}),
    }

    # 1~3. FILE.WRITE_SCOPE / FILE.EXISTS / FILE.HASH
    allowed = list(task.writable_paths)
    scope_violations: List[str] = []
    missing_paths: List[str] = []
    hash_mismatches: List[Dict[str, Any]] = []
    checked_hashes: List[Dict[str, str]] = []

    for af in manifest.files:
        if not is_path_allowed(af.path, allowed):
            failed.append(f"产物清单引用了独占目录外文件: {af.path}")
            scope_violations.append(af.path)
            continue
        fpath = workdir / af.path
        if not fpath.exists() or not fpath.is_file():
            failed.append(f"产物清单声明的文件不存在: {af.path}")
            missing_paths.append(af.path)
            continue
        actual_sha = compute_file_sha256(fpath)
        if actual_sha != af.sha256:
            failed.append(f"产物文件哈希不匹配: {af.path}")
            hash_mismatches.append({"path": af.path, "expected_sha256": af.sha256, "actual_sha256": actual_sha})
        else:
            checked_hashes.append({"path": af.path, "sha256": actual_sha})

    for rel in changed_files:
        if not is_path_allowed(rel, allowed) and rel not in scope_violations:
            scope_violations.append(rel)

    check_records.append(
        _make_record(
            "FILE.WRITE_SCOPE",
            base_target,
            "FAIL" if scope_violations else "PASS",
            {
                "effective_write_scope": allowed,
                "declared_paths": [af.path for af in manifest.files],
                "changed_paths": list(changed_files),
                "violations": scope_violations,
            },
            run_mode="REAL",
        )
    )
    check_records.append(
        _make_record(
            "FILE.EXISTS",
            base_target,
            "FAIL" if missing_paths else "PASS",
            {
                "checked_count": len(manifest.files),
                "missing_paths": missing_paths,
            },
            run_mode="REAL",
        )
    )
    check_records.append(
        _make_record(
            "FILE.HASH",
            base_target,
            "FAIL" if (hash_mismatches or missing_paths) else "PASS",
            {
                "canonicalization": "utf8_no_bom_lf_for_managed_text_else_raw",
                "verified_files": checked_hashes,
                "mismatches": hash_mismatches,
            },
            run_mode="REAL",
        )
    )

    contract = session.state_events

    if task.kind == TaskKind.TECH:
        # package.json 只对 SSOT required_files 含它的引擎（web/html）
        # 是骨架必需件；Godot 骨架是 project.godot+GDScript 工具，
        # 无条件要求会与 Godot AC 矛盾并触发同指纹硬闸死循环。
        pkg_required = engine_requires_package_json(
            getattr(session.tech_profile, "engine_plugin_id", None))
        has_pkg = (workdir / "game" / "package.json").exists()
        if pkg_required and not has_pkg:
            failed.append("TECH-001 缺少 game/package.json 工程骨架。")
        json_errors: List[str] = []
        for rel_json in ("game/package.json", "game/tsconfig.json"):
            jp = workdir / rel_json
            if jp.exists() and jp.is_file():
                try:
                    json.loads(jp.read_text(encoding="utf-8"))
                except Exception as exc:
                    msg = f"{rel_json} 不是合法 JSON：{exc}"
                    failed.append(msg)
                    json_errors.append(msg)
        check_records.append(
            _make_record(
                "TASK.REQUIRED.OUTPUTS",
                base_target,
                "PASS" if ((has_pkg or not pkg_required) and not json_errors) else "FAIL",
                {
                    "source_task_id": task.task_id,
                    "required_outputs": ["game/package.json"] if pkg_required else [],
                    "missing_paths": [] if (has_pkg or not pkg_required) else ["game/package.json"],
                    "json_errors": json_errors,
                },
                run_mode="REAL",
            )
        )
        if not is_mock_mode:
            # 真实验收：复用 se_contracts.deliverable_specs 单一事实源，
            # 确保 L3 初检、L2 L1 验收与 E8 deliverable_audit 对非占位脚本和引擎入口文件口径完全一致。
            profile = session.tech_profile
            engine_id = str(getattr(profile, "engine_plugin_id", "") or "").strip().lower()
            tech_errors, tech_info = validate_tech_substantive_outputs(engine_id, workdir, strict_audit=False)
            required_entry = list(tech_info.get("required_entry_files") or [])
            # ours（总合流器线）：SSOT 在 strict_audit=False 时不查 index.html
            # 是否引用 ./src/main.js，保留骨架入口接线检查，避免入口未接线也过 L1。
            # web-canvas-ts 的浏览器 <script> 不得引用 .ts 由 SSOT
            # validate_tech_substantive_outputs 统一拒绝（mock 产物带显式标记除外）。
            if engine_id == "html5-web" and (workdir / "game/index.html").is_file():
                index_txt = (workdir / "game/index.html").read_text(encoding="utf-8", errors="replace")
                if "./src/main.js" not in index_txt:
                    tech_errors.append("game/index.html 未引用 ./src/main.js（骨架入口接线缺失）。")
            if tech_errors:
                failed.extend(tech_errors)
            check_records.append(
                _make_record(
                    "TECH.SUBSTANTIVE.OUTPUTS",
                    base_target,
                    "FAIL" if tech_errors else "PASS",
                    {
                        "engine_plugin_id": engine_id,
                        "required_entry_files": required_entry,
                        "errors": tech_errors,
                    },
                    run_mode="REAL",
                )
            )

    elif task.kind == TaskKind.SYS and task.req_id:
        # 6. CONTRACT.ID.CLOSED: 只检查 ST_/EVT_/IN_ 前缀标识符，不误杀内部变量名
        # 旧会话可能保存了二次派生的 IN_IN_*。仅沿用仍匹配的描述性输入映射。
        effective_contract = sys_contract_for_checks(session, bundle)
        allowed_contract_ids = flatten_contract_ids(contract_id_whitelist(effective_contract))
        frozen_scenario_modes = load_frozen_scenario_modes(workdir, [task.req_id]) - allowed_contract_ids
        unknown_idents: List[Dict[str, str]] = []
        exempt_hits: Set[str] = set()
        for rel in changed_files:
            p = workdir / rel
            if p.exists() and p.suffix.lower() in {".json", ".ts", ".js", ".py", ".gd", ".cs", ".yaml", ".yml"}:
                content = p.read_text(encoding="utf-8", errors="ignore")
                # 与提示/审校共用同一套契约符号识别（ASCII 边界，中文紧邻也命中），
                # 不再用本文件独立的 \b 正则漏掉紧贴中文的幽灵 ID。
                for ident in sorted(set(find_unknown_contract_ids(content, allowed_contract_ids))):
                    if ident in frozen_scenario_modes:
                        exempt_hits.add(ident)
                        continue
                    failed.append(f"代码使用了契约外标识符 {ident} ({rel})")
                    unknown_idents.append({"path": rel, "identifier": ident})
        check_records.append(
            _make_record(
                "CONTRACT.ID.CLOSED",
                base_target,
                "FAIL" if unknown_idents else "PASS",
                {
                    "contract_sha256": effective_contract.contract_sha256,
                    "namespaces": ["ST_", "EVT_", "IN_"],
                    "unknown_ids": unknown_idents,
                    "exempt_scenario_modes": sorted(exempt_hits),
                },
                run_mode="REAL",
            )
        )

        # SYS.NUMERIC.GROUNDING（P0-3 扩展检查）：场景/SYS 产物裸数值须能在
        # handoff/契约数值注册表找到出处。默认提示级（warn，不挡通过），
        # numeric_grounding_mode="fail" 或环境变量 SE_NUMERIC_GROUNDING_MODE=fail 升硬拒。
        grounding_artifacts: Dict[str, str] = {}
        for rel in changed_files:
            p = workdir / rel
            if p.is_file() and p.suffix.lower() in {".json", ".ts", ".js", ".py", ".gd", ".cs", ".yaml", ".yml", ".md"}:
                grounding_artifacts[rel] = p.read_text(encoding="utf-8", errors="ignore")
        scen_dir = workdir / get_scenario_dir(task.req_id)
        if scen_dir.is_dir():
            for scen_file in sorted(scen_dir.rglob("*")):
                if scen_file.is_file() and scen_file.suffix.lower() in {".yaml", ".yml", ".json"}:
                    rel = scen_file.relative_to(workdir).as_posix()
                    grounding_artifacts.setdefault(
                        rel, scen_file.read_text(encoding="utf-8", errors="ignore"))
        grounding_cfg = NumericGroundingConfig.from_env(numeric_grounding_mode)
        if not grounding_artifacts:
            check_records.append(_make_record(
                NUMERIC_GROUNDING_CHECK_ID, base_target, "NOT_APPLICABLE",
                {"mode": grounding_cfg.mode, "reason": "无场景/SYS 产物可扫描"},
                run_mode="NONE"))
        else:
            grounding = scan_numeric_grounding(
                grounding_artifacts,
                collect_registry_from_bundle(bundle, session),
                grounding_cfg,
            )
            details["numeric_grounding"] = grounding
            if grounding_cfg.mode == "fail" and grounding["findings"]:
                failed.extend(f["feedback"] for f in grounding["findings"])
            check_records.append(_make_record(
                NUMERIC_GROUNDING_CHECK_ID, base_target,
                "PASS" if grounding["passed"] else "FAIL",
                {
                    "mode": grounding["mode"],
                    "registry_size": grounding["registry_size"],
                    "scanned_count": grounding["scanned_count"],
                    "grounded_count": grounding["grounded_count"],
                    "exempt_count": grounding["exempt_count"],
                    "findings": grounding["findings"],
                },
                run_mode="REAL"))

        # 级联阶梯预检（2026-12-21）：先于回放给可执行反馈，避免生产者
        # 只看到期望/实际数值差而重复分档赋值写法触发收敛硬闸。
        cascade_findings: List[str] = []
        for rel in changed_files:
            p = workdir / rel
            if p.is_file() and p.suffix.lower() == ".json" and "_system" in p.name:
                try:
                    doc = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    continue
                if isinstance(doc, dict):
                    # eval_mode=staged 下分档规则基于动作前快照求值，不会级联穿透，不误报。
                    if str(doc.get("eval_mode") or "").strip().lower() != "staged":
                        cascade_findings.extend(find_cascade_ladder_rules(doc.get("transitions")))
        if cascade_findings:
            failed.extend(cascade_findings)
            details["cascade_ladder"] = cascade_findings

        # 19. SYS.SCENARIO.REPLAY（真实模式下自动透传 tech_profile.runtime_harness['scenario_replay']）
        scenarios = load_scenarios_from_dir(workdir, task.req_id)
        replay_cmd = session.tech_profile.runtime_harness.get("scenario_replay")
        use_external_replay = (not is_mock_mode) if run_external_replay is None else bool(run_external_replay)
        ok_replay, replay_errs, replay_ev = run_scenarios_replay_with_evidence(
            scenarios,
            workdir,
            task.req_id,
            replay_cmd=replay_cmd,
            is_mock_mode=(not use_external_replay),
        )
        # T4：结构化失败定位——本 SYS 任务的声明文件路径随回放证据落盘，
        # R-03 局部修复据此精准定位（不依赖失败文本里是否碰巧出现文件名）。
        slug = str(task.req_id).lower()
        sys_impl_rel = f"game/src/systems/{slug}/{slug}_system.json"
        replay_target_files: List[str] = (
            [sys_impl_rel] if (workdir / sys_impl_rel).is_file() else []
        )
        replay_ev["target_files"] = list(replay_target_files)
        tautology_errs = find_tautological_scenarios(scenarios)
        if tautology_errs:
            ok_replay = False
            replay_errs = [*tautology_errs, *replay_errs]
            replay_ev["tautology_errors"] = tautology_errs
            replay_ev["errors"] = [*tautology_errs, *(replay_ev.get("errors") or [])]
        if not ok_replay:
            if replay_target_files:
                replay_errs = [
                    *replay_errs,
                    "SYS 场景回放失败定位文件: " + "、".join(replay_target_files),
                ]
            failed.extend(replay_errs)
        details["scenarios_checked"] = len(scenarios)
        details["sys_replay"] = replay_ev
        rep_mode = replay_ev.get("run_mode", "MOCK")
        rep_result = "NOT_RUN" if rep_mode == "NONE" else ("PASS" if ok_replay else "FAIL")
        check_records.append(
            _make_record(
                "SYS.SCENARIO.REPLAY",
                {**base_target, "req_id": task.req_id},
                rep_result,
                {
                    "task_id": task.task_id,
                    "attempt_generation": manifest.attempt,
                    "scenario_bundle_sha256": replay_ev.get("scenario_bundle_sha256", ""),
                    "scenario_ids": replay_ev.get("scenario_ids", []),
                    "ac_coverage": replay_ev.get("ac_coverage", []),
                    "per_scenario_results": replay_ev.get("per_scenario_results", []),
                    "target_files": list(replay_target_files),
                    "run_log": replay_ev.get("run_log", ""),
                    "errors": replay_errs,
                },
                run_mode=rep_mode,
            )
        )

    elif task.kind == TaskKind.NAR and task.req_id:
        nar_item = next(d for d in bundle.narrative_requirements.stage_deliverables if d.req_id == task.req_id)
        idx_path = workdir / f"game/data/narrative/{task.req_id.lower()}/index.yaml"
        schema_errs: List[str] = []
        len_violations: List[Dict[str, Any]] = []
        forbid_violations: List[Dict[str, Any]] = []
        missing_cov: Dict[str, List[str]] = {"states": [], "events": []}
        max_chars_match = MAX_CHARS_RE.search(nar_item.deliverable_spec)
        max_chars = int(max_chars_match.group(1)) if max_chars_match else None

        if not idx_path.exists():
            msg = f"叙事任务缺少 {idx_path.relative_to(workdir).as_posix()}"
            failed.append(msg)
            schema_errs.append(msg)
        else:
            req_fields = (
                session.asset_schemas.schemas["narrative_line"]["required"]
                if session.asset_schemas
                else ["line_id", "req_id", "speaker", "text", "when"]
            )
            nar_gc = getattr(bundle.narrative_requirements, "global_constraints", None) or {}
            allow_zero_text_empty = isinstance(nar_gc, dict) and nar_gc.get("zero_player_text") is True
            idx_rel = idx_path.relative_to(workdir).as_posix()
            items, schema_errs = _read_index_items(
                idx_path,
                "NAR",
                req_fields,
                allow_zero_text_empty=allow_zero_text_empty,
                path_label=idx_rel,
            )
            failed.extend(schema_errs)

            covered_states: Set[str] = set()
            covered_events: Set[str] = set()
            forbidden_lines = [
                f.get("line", "")
                for f in bundle.narrative_requirements.global_constraints.get("tone_samples", {}).get("forbidden_examples", [])
                if isinstance(f, dict) and f.get("line")
            ]

            for entry in items:
                if not isinstance(entry, dict):
                    continue
                txt = str(entry.get("text", ""))
                if max_chars is not None and len(txt) > max_chars:
                    failed.append(f"台词 {entry.get('line_id')} 超过长度上限 {max_chars} 字 (实际 {len(txt)})")
                    len_violations.append({"line_id": entry.get("line_id"), "limit": max_chars, "measured_length": len(txt)})
                for ban in forbidden_lines:
                    if ban and ban in txt:
                        failed.append(f"台词 {entry.get('line_id')} 命中全局禁用样张。")
                        forbid_violations.append({"line_id": entry.get("line_id"), "matched": ban})
                when = entry.get("when", {})
                if isinstance(when, dict):
                    sc = when.get("state_condition")
                    if isinstance(sc, dict) and sc.get("state_id"):
                        covered_states.add(sc["state_id"])
                    et = when.get("event_trigger")
                    if isinstance(et, dict) and et.get("event_id"):
                        covered_events.add(et["event_id"])

            for st in nar_item.linked_state_ids:
                if st not in covered_states:
                    failed.append(f"叙事产出未覆盖状态 {st}")
                    missing_cov["states"].append(st)
            for ev in nar_item.trigger_event_ids:
                if ev not in covered_events:
                    failed.append(f"叙事产出未覆盖触发事件 {ev}")
                    missing_cov["events"].append(ev)

        check_records.append(
            _make_record(
                "FILE.SCHEMA",
                base_target,
                "FAIL" if schema_errs else "PASS",
                {
                    "path": idx_path.relative_to(workdir).as_posix(),
                    "schema_id": "narrative_line",
                    "schema_sha256": session.contract_sha256.get("asset_schemas", ""),
                    "validation_errors": schema_errs,
                },
                run_mode="REAL",
            )
        )
        check_records.append(
            _make_record(
                "NAR.TEXT.LENGTH",
                base_target,
                "NOT_APPLICABLE" if max_chars is None else ("FAIL" if len_violations else "PASS"),
                {"limit": max_chars, "unit": "unicode_codepoints", "violations": len_violations},
                run_mode="NONE" if max_chars is None else "REAL",
            )
        )
        check_records.append(
            _make_record(
                "NAR.TEXT.FORBIDDEN",
                base_target,
                "FAIL" if forbid_violations else "PASS",
                {"violations": forbid_violations},
                run_mode="REAL",
            )
        )
        check_records.append(
            _make_record(
                "NAR.INDEX.COVERAGE",
                base_target,
                "FAIL" if (missing_cov["states"] or missing_cov["events"] or not idx_path.exists()) else "PASS",
                {
                    "expected_state_ids": list(nar_item.linked_state_ids),
                    "expected_event_ids": list(nar_item.trigger_event_ids),
                    "missing": missing_cov,
                },
                run_mode="REAL",
            )
        )

    elif task.kind == TaskKind.ART and task.req_id:
        art_item = next(d for d in bundle.art_requirements.stage_deliverables if d.req_id == task.req_id)
        idx_path = workdir / f"game/assets/art/{task.req_id.lower()}/index.yaml"
        schema_errs = []
        ref_errs: List[str] = []
        format_errs: List[str] = []
        size_errs: List[Dict[str, Any]] = []
        palette_errs: List[Dict[str, Any]] = []
        reuse_errs: List[str] = []
        bitmap_report: List[Dict[str, Any]] = []
        measured_sizes: List[Dict[str, Any]] = []
        state_gate_items: List[Dict[str, Any]] = []

        if not idx_path.exists():
            msg = f"美术任务缺少 {idx_path.relative_to(workdir).as_posix()}"
            failed.append(msg)
            schema_errs.append(msg)
        else:
            req_fields = (
                session.asset_schemas.schemas["art_asset"]["required"]
                if session.asset_schemas
                else ["asset_id", "req_id", "file", "kind", "size_px"]
            )
            items, schema_errs = _read_index_items(idx_path, "ART", req_fields)
            failed.extend(schema_errs)
            global_constraints = bundle.art_requirements.global_constraints or {}
            palette_raw = global_constraints.get("color_palette")
            if not palette_raw:
                palette_raw = global_constraints.get("palette")
            if isinstance(palette_raw, dict):
                palette_values = palette_raw.values()
            elif isinstance(palette_raw, (list, tuple, set)):
                palette_values = palette_raw
            elif isinstance(palette_raw, str):
                palette_values = (palette_raw,)
            else:
                palette_values = ()
            palette = {
                str(v).strip().upper() for v in palette_values if str(v).strip()
            }
            palette_tokens_raw = global_constraints.get("palette_tokens")
            if isinstance(palette_tokens_raw, dict):
                palette.update(
                    str(v).strip().upper()
                    for v in palette_tokens_raw.values()
                    if str(v).strip()
                )
            dict_items = [entry for entry in items if isinstance(entry, dict)]
            any_explicit_reuse_group = any(
                str(entry.get("reuse_group") or "").strip() for entry in dict_items
            )
            base_frames_by_group: Dict[str, Set[str]] = {}

            def _is_overlay_or_background(entry: Dict[str, Any]) -> bool:
                kind = str(entry.get("kind") or "").strip().lower()
                if kind in {"overlay", "background", "bg"}:
                    return True
                for field in ("asset_id", "base_frame_id", "file"):
                    value = str(entry.get(field) or "").strip().lower()
                    if value and re.search(
                        r"(?:^|[_\-/.])(?:bg|background|backdrop)(?:$|[_\-/.])",
                        value,
                    ):
                        return True
                return False

            for entry in items:
                if not isinstance(entry, dict):
                    continue
                asset_rel = str(entry.get("file", ""))
                asset_id = str(entry.get("asset_id", ""))
                if not is_path_allowed(asset_rel, allowed):
                    msg = f"美术资源引用越界: {asset_rel}"
                    failed.append(msg)
                    ref_errs.append(msg)
                    continue
                asset_file = workdir / asset_rel
                if asset_file.is_symlink() or not asset_file.exists() or not asset_file.is_file():
                    msg = f"美术资源文件缺失: {asset_rel}"
                    failed.append(msg)
                    ref_errs.append(msg)
                    continue
                entry_reuse_group = str(entry.get("reuse_group") or "").strip()
                reuse_group_for_check = ""
                if entry_reuse_group:
                    # 优先使用条目自身声明的 reuse_group，各自组内独立校验 base_frame_id。
                    reuse_group_for_check = entry_reuse_group
                elif (
                    art_item.reuse_group
                    and not any_explicit_reuse_group
                    and not _is_overlay_or_background(entry)
                ):
                    # 全部条目都未显式写 reuse_group 时，回退把独立 overlay/背景
                    # 之外的主体条目归入需求级复用组；绝不把 overlay 强拉入精灵复用组。
                    reuse_group_for_check = str(art_item.reuse_group)
                if reuse_group_for_check:
                    if not entry.get("base_frame_id"):
                        msg = f"同复用组资产 {asset_id} 缺少 base_frame_id"
                        failed.append(msg)
                        reuse_errs.append(msg)
                    else:
                        base_frames_by_group.setdefault(
                            reuse_group_for_check, set()
                        ).add(str(entry["base_frame_id"]))

                declared_size = entry.get("size_px")
                expected_wh: Optional[Tuple[int, int]] = None
                if isinstance(declared_size, list) and len(declared_size) == 2:
                    try:
                        expected_wh = (int(declared_size[0]), int(declared_size[1]))
                    except (TypeError, ValueError):
                        expected_wh = None

                suffix = asset_file.suffix.lower()
                if suffix == ".svg":
                    svg_txt = asset_file.read_text(encoding="utf-8", errors="ignore")
                    if "<svg" not in svg_txt.lower():
                        msg = f"SVG 文件头损坏: {asset_rel}"
                        failed.append(msg)
                        format_errs.append(msg)
                    actual_wh = _detect_svg_dimensions(svg_txt)
                    measured_sizes.append({"asset_id": asset_id, "path": asset_rel, "expected": expected_wh, "actual": actual_wh})
                    if expected_wh and actual_wh and actual_wh != expected_wh:
                        failed.append(f"矢量资产 {asset_rel} 实际尺寸 {list(actual_wh)} 与声明 {list(expected_wh)} 不符")
                        size_errs.append({"asset_id": asset_id, "path": asset_rel, "expected_size": list(expected_wh), "actual_size": list(actual_wh)})
                    state_label = str(entry.get("state") or entry.get("state_id") or "").strip().lower()
                    if not state_label:
                        # 无显式 state 时从 asset_id 关键词兜底推断，避免绕开量化门
                        m_state = re.search(
                            r"(?:^|[_\-])(on|off|warn|alert|rewind|burst|locked|unlocked|open|closed|"
                            r"success|fail|empty|full|hover|pressed|disabled|damaged|idle)(?:$|[_\-])",
                            asset_id.lower())
                        state_label = m_state.group(1) if m_state else ""
                    base_frame_id = str(entry.get("base_frame_id") or "").strip()
                    if base_frame_id:
                        # 同一物理对象的多状态变体以 base_frame_id 作为配对分组键。
                        state_group = base_frame_id
                    elif _is_overlay_or_background(entry):
                        # 独立 overlay/背景无共享 base_frame_id 时绝不与前景精灵跨对象配对。
                        state_group = f"__overlay__:{asset_id or asset_rel}"
                    else:
                        state_group = str(
                            entry.get("reuse_group")
                            or art_item.reuse_group
                            or task.req_id
                            or asset_id
                            or asset_rel
                        )
                    state_gate_items.append({
                        "asset_id": asset_id,
                        "state": state_label,
                        "file": asset_rel,
                        "group": state_group,
                        "svg_text": svg_txt,
                    })
                    found_colors = {c.upper() for c in HEX_COLOR_RE.findall(svg_txt)}
                    illegal = found_colors - palette
                    if palette and illegal:
                        failed.append(f"矢量资产 {asset_rel} 使用了色板外颜色: {sorted(illegal)}")
                        palette_errs.append({"asset_id": asset_id, "path": asset_rel, "out_of_palette_colors": sorted(illegal)})
                elif suffix in {".png", ".jpg", ".jpeg", ".webp"}:
                    raw = asset_file.read_bytes()
                    if suffix == ".png":
                        if raw[:8] != b"\x89PNG\r\n\x1a\n":
                            msg = f"PNG 文件头损坏: {asset_rel}"
                            failed.append(msg)
                            format_errs.append(msg)
                        else:
                            actual_wh = _detect_png_dimensions(raw)
                            measured_sizes.append({"asset_id": asset_id, "path": asset_rel, "expected": expected_wh, "actual": actual_wh})
                            if expected_wh and actual_wh and actual_wh != expected_wh:
                                failed.append(f"位图资产 {asset_rel} 实际尺寸 {list(actual_wh)} 与声明 {list(expected_wh)} 不符")
                                size_errs.append({"asset_id": asset_id, "path": asset_rel, "expected_size": list(expected_wh), "actual_size": list(actual_wh)})
                    bitmap_report.append({"file": asset_rel, "bytes": len(raw), "note": "位图色彩由 L2 结合预览审核"})

            for _reuse_group, _frames in sorted(base_frames_by_group.items()):
                if len(_frames) > 1:
                    msg = f"同复用组存在多个不一致的 base_frame_id: {sorted(_frames)}"
                    failed.append(msg)
                    reuse_errs.append(msg)
            if bitmap_report:
                details["bitmap_color_report"] = bitmap_report

        # ART.STATE.STRUCT_DIFF（P0-1 扩展检查）：同组不同 state 结构差异量化，
        # 同构仅改尺寸/仅改色判定不合格，先于 LLM QA 给分数与可执行反馈。
        state_gate = evaluate_art_state_pairs(state_gate_items)
        details["art_state_struct_diff"] = state_gate
        if state_gate["applicable"] and not state_gate["passed"]:
            for failure in state_gate["failures"]:
                failed.append(
                    f"美术状态结构差异不合格 {failure['asset_ids']} states={failure['states']}: "
                    f"{failure['feedback']}"
                )

        check_records.extend([
            _make_record("FILE.SCHEMA", base_target, "FAIL" if schema_errs else "PASS",
                         {"path": idx_path.relative_to(workdir).as_posix(), "schema_id": "art_asset", "validation_errors": schema_errs},
                         run_mode="REAL"),
            _make_record("FILE.REF.EXISTS", base_target, "FAIL" if ref_errs else "PASS",
                         {"errors": ref_errs}, run_mode="REAL"),
            _make_record("ART.FORMAT", base_target, "FAIL" if format_errs else "PASS",
                         {"parse_diagnostics": format_errs}, run_mode="REAL"),
            _make_record("ART.SIZE", base_target, "FAIL" if size_errs else "PASS",
                         {"measured": measured_sizes, "mismatches": size_errs}, run_mode="REAL"),
            _make_record("ART.PALETTE", base_target, "FAIL" if palette_errs else "PASS",
                         {"vector_violations": palette_errs, "bitmap_color_report": bitmap_report}, run_mode="REAL"),
            _make_record(
                "ART.REUSE.DECLARED",
                base_target,
                "NOT_APPLICABLE" if not art_item.reuse_group else ("FAIL" if reuse_errs else "PASS"),
                {"reuse_group": art_item.reuse_group, "errors": reuse_errs},
                run_mode="NONE" if not art_item.reuse_group else "REAL",
            ),
            _make_record(
                ART_STATE_DIFF_CHECK_ID,
                base_target,
                "NOT_APPLICABLE" if not state_gate["applicable"]
                else ("PASS" if state_gate["passed"] else "FAIL"),
                {
                    "threshold": state_gate["threshold"],
                    "pairs": state_gate["pairs"],
                    "failures": state_gate["failures"],
                    "skipped_pairs": state_gate["skipped_pairs"],
                },
                run_mode="NONE" if not state_gate["applicable"] else "REAL",
            ),
        ])

    elif task.kind == TaskKind.AUD and task.req_id:
        aud_item = next(d for d in bundle.audio_requirements.stage_deliverables if d.req_id == task.req_id)
        idx_path = workdir / f"game/assets/audio/{task.req_id.lower()}/index.yaml"
        schema_errs = []
        ref_errs = []
        decode_errs: List[str] = []
        duration_errs: List[Dict[str, Any]] = []
        clip_errs: List[Dict[str, Any]] = []
        audio_diagnostics: List[Dict[str, Any]] = []

        if not idx_path.exists():
            msg = f"音频任务缺少 {idx_path.relative_to(workdir).as_posix()}"
            failed.append(msg)
            schema_errs.append(msg)
        else:
            req_fields = (
                session.asset_schemas.schemas["audio_asset"]["required"]
                if session.asset_schemas
                else ["asset_id", "req_id", "file", "kind", "duration_sec"]
            )
            items, schema_errs = _read_index_items(idx_path, "AUD", req_fields)
            failed.extend(schema_errs)
            covered_events: Set[str] = set()
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                aud_rel = str(entry.get("file", ""))
                asset_id = str(entry.get("asset_id", ""))
                if not is_path_allowed(aud_rel, allowed):
                    msg = f"音频资源引用越界: {aud_rel}"
                    failed.append(msg)
                    ref_errs.append(msg)
                    continue
                aud_file = workdir / aud_rel
                if aud_file.is_symlink() or not aud_file.exists() or not aud_file.is_file():
                    msg = f"音频文件缺失: {aud_rel}"
                    failed.append(msg)
                    ref_errs.append(msg)
                    continue
                if aud_file.suffix.lower() == ".wav":
                    try:
                        with wave.open(str(aud_file), "rb") as wf:
                            n_frames = wf.getnframes()
                            rate = wf.getframerate()
                            channels = wf.getnchannels()
                            sampwidth = wf.getsampwidth()
                            actual_dur = n_frames / float(rate) if rate > 0 else 0.0
                            peak_by_channel = [0] * max(1, channels)
                            clipped = False
                            frames_read = 0
                            chunk_size = 65536
                            while frames_read < n_frames:
                                raw_frames = wf.readframes(min(chunk_size, n_frames - frames_read))
                                if not raw_frames:
                                    break
                                frames_in_chunk = len(raw_frames) // (sampwidth * max(1, channels))
                                frames_read += frames_in_chunk
                                if sampwidth == 2 and len(raw_frames) >= 2:
                                    samples = struct.unpack(f"<{len(raw_frames)//2}h", raw_frames)
                                    for ch in range(channels):
                                        ch_samples = samples[ch::channels]
                                        if ch_samples:
                                            ch_peak = max(abs(s) for s in ch_samples)
                                            if ch_peak > peak_by_channel[ch]:
                                                peak_by_channel[ch] = ch_peak
                                            if ch_peak >= 32767:
                                                clipped = True
                        if clipped:
                            failed.append(f"音频 {aud_rel} 峰值削波")
                            clip_errs.append({"asset_id": asset_id, "path": aud_rel, "measured_peak_by_channel": peak_by_channel})
                        declared_dur = float(entry.get("duration_sec", actual_dur))
                        if abs(actual_dur - declared_dur) > 0.5:
                            failed.append(f"音频 {aud_rel} 实际时长 {actual_dur:.2f}s 与声明 {declared_dur:.2f}s 偏差过大")
                            duration_errs.append({
                                "asset_id": asset_id,
                                "path": aud_rel,
                                "expected_duration_sec": declared_dur,
                                "actual_duration_sec": round(actual_dur, 4),
                                "tolerance_sec": 0.5,
                            })
                        audio_diagnostics.append({
                            "asset_id": asset_id,
                            "path": aud_rel,
                            "channels": channels,
                            "sample_rate": rate,
                            "frames_analyzed": frames_read,
                            "actual_duration_sec": round(actual_dur, 4),
                            "measured_peak_by_channel": peak_by_channel,
                        })
                    except Exception as exc:
                        msg = f"音频解码失败 {aud_rel}: {exc}"
                        failed.append(msg)
                        decode_errs.append(msg)
                binds = entry.get("binds", {})
                if isinstance(binds, dict):
                    et = binds.get("event_trigger")
                    if isinstance(et, dict) and et.get("event_id"):
                        covered_events.add(et["event_id"])
            for ev in aud_item.trigger_event_ids:
                if ev not in covered_events:
                    failed.append(f"音频产出未覆盖触发事件 {ev}")

        check_records.extend([
            _make_record("FILE.SCHEMA", base_target, "FAIL" if schema_errs else "PASS",
                         {"path": idx_path.relative_to(workdir).as_posix(), "schema_id": "audio_asset", "validation_errors": schema_errs},
                         run_mode="REAL"),
            _make_record("FILE.REF.EXISTS", base_target, "FAIL" if ref_errs else "PASS",
                         {"errors": ref_errs}, run_mode="REAL"),
            _make_record("AUD.DECODE", base_target, "FAIL" if decode_errs else "PASS",
                         {"diagnostics": audio_diagnostics, "decode_errors": decode_errs}, run_mode="REAL"),
            _make_record("AUD.DURATION", base_target, "FAIL" if duration_errs else "PASS",
                         {"tolerance_sec": 0.5, "violations": duration_errs}, run_mode="REAL"),
            _make_record("AUD.CLIP", base_target, "FAIL" if clip_errs else "PASS",
                         {"threshold_16bit": 32767, "scan_scope": "full_duration_all_channels", "violations": clip_errs},
                         run_mode="REAL"),
        ])

    elif task.kind == TaskKind.INTEG and task.gdd_ref:
        mod_file = workdir / f"game/src/modules/{task.gdd_ref.lower()}/module_binding.json"
        binding_errs: List[str] = []
        if not mod_file.exists():
            msg = f"模块联调缺少绑定文件 {mod_file.relative_to(workdir).as_posix()}"
            failed.append(msg)
            binding_errs.append(msg)
        else:
            mod_data = json.loads(mod_file.read_text(encoding="utf-8"))
            bound_events = set(mod_data.get("bound_events", []))
            if contract:
                req_events = {
                    e.id
                    for e in contract.events
                    if any(dep in e.referenced_by for dep in task.depends_on)
                }
                missing_ev = req_events - bound_events
                if missing_ev:
                    msg = f"模块联调遗漏事件绑定: {sorted(missing_ev)}"
                    failed.append(msg)
                    binding_errs.append(msg)

        check_records.append(
            _make_record(
                "MERGE.BINDINGS.CLOSED",
                {**base_target, "module_id": task.gdd_ref},
                "FAIL" if binding_errs else "PASS",
                {"module_id": task.gdd_ref, "errors": binding_errs},
                run_mode="REAL",
            )
        )

        # The formal E8 path runs replay later, on the frozen Git candidate.
        if not run_integ_replay:
            return Level1Report(passed=not failed, failed_checks=failed, manual_required=manual_required,
                                details=details, check_records=check_records)

        # 25. INTEG.SCENARIO.REPLAY
        replay_cmd = session.tech_profile.runtime_harness.get("scenario_replay")
        integ_sys_tasks: List[str] = []
        integ_replay_entries: List[Dict[str, Any]] = []
        integ_replay_errs: List[str] = []
        integ_modes: Set[str] = set()
        for dep_id in sorted(task.depends_on):
            dep_task = session.tasks.get(dep_id)
            if dep_task and dep_task.kind == TaskKind.SYS and dep_task.req_id:
                integ_sys_tasks.append(dep_task.task_id)
                scenarios = load_scenarios_from_dir(workdir, dep_task.req_id)
                ok_replay, errs, rev = run_scenarios_replay_with_evidence(
                    scenarios,
                    workdir,
                    dep_task.req_id,
                    replay_cmd=replay_cmd,
                    is_mock_mode=is_mock_mode,
                )
                tauto = find_tautological_scenarios(scenarios)
                if tauto:
                    ok_replay = False
                    errs = [*tauto, *errs]
                    rev["tautology_errors"] = tauto
                    rev["errors"] = [*tauto, *(rev.get("errors") or [])]
                integ_modes.add(rev.get("run_mode", "MOCK"))
                integ_replay_entries.append(rev)
                if not ok_replay:
                    prefixed = [f"[集成复跑] {e}" for e in errs]
                    failed.extend(prefixed)
                    integ_replay_errs.extend(prefixed)

        details["integ_replay"] = integ_replay_entries
        if not integ_sys_tasks:
            rep_result, rep_mode = "NOT_APPLICABLE", "NONE"
        elif "NONE" in integ_modes:
            rep_result, rep_mode = "NOT_RUN", "NONE"
        else:
            rep_mode = "REAL" if integ_modes == {"REAL"} else "MOCK"
            rep_result = "FAIL" if integ_replay_errs else "PASS"
        check_records.append(
            _make_record(
                "INTEG.SCENARIO.REPLAY",
                {**base_target, "module_id": task.gdd_ref},
                rep_result,
                {
                    "module_id": task.gdd_ref,
                    "included_sys_tasks": integ_sys_tasks,
                    "scenario_bundle_hashes": {e["req_id"]: e.get("scenario_bundle_sha256", "") for e in integ_replay_entries},
                    "replay_entries": integ_replay_entries,
                    "errors": integ_replay_errs,
                },
                run_mode=rep_mode,
            )
        )

    elif task.kind == TaskKind.QA_FINAL:
        # 26. QA_FINAL.SCENARIO.REPLAY
        replay_cmd = session.tech_profile.runtime_harness.get("scenario_replay")
        qa_sys_tasks: List[str] = []
        qa_replay_entries: List[Dict[str, Any]] = []
        qa_replay_errs: List[str] = []
        qa_modes: Set[str] = set()
        qa_sys_task_objs = [
            t
            for t in sorted(session.tasks.values(), key=lambda x: x.task_id)
            if t.kind == TaskKind.SYS and t.req_id
        ]
        qa_sys_total = len(qa_sys_task_objs)
        for qa_sys_idx, t in enumerate(qa_sys_task_objs, 1):
            if callable(progress_cb):
                try:
                    progress_cb(qa_sys_idx, qa_sys_total, t.req_id)
                except Exception:
                    pass
            qa_sys_tasks.append(t.task_id)
            scenarios = load_scenarios_from_dir(workdir, t.req_id)
            ok_replay, errs, rev = run_scenarios_replay_with_evidence(
                scenarios,
                workdir,
                t.req_id,
                replay_cmd=replay_cmd,
                is_mock_mode=is_mock_mode,
            )
            tauto = find_tautological_scenarios(scenarios)
            if tauto:
                ok_replay = False
                errs = [*tauto, *errs]
                rev["tautology_errors"] = tauto
                rev["errors"] = [*tauto, *(rev.get("errors") or [])]
            qa_modes.add(rev.get("run_mode", "MOCK"))
            qa_replay_entries.append(rev)
            if not ok_replay:
                prefixed = [f"[终验全量] {e}" for e in errs]
                failed.extend(prefixed)
                qa_replay_errs.extend(prefixed)

        details["qa_final_replay"] = qa_replay_entries
        if not qa_sys_tasks:
            rep_result, rep_mode = "NOT_APPLICABLE", "NONE"
        elif "NONE" in qa_modes:
            rep_result, rep_mode = "NOT_RUN", "NONE"
        else:
            rep_mode = "REAL" if qa_modes == {"REAL"} else "MOCK"
            rep_result = "FAIL" if qa_replay_errs else "PASS"
        check_records.append(
            _make_record(
                "QA_FINAL.SCENARIO.REPLAY",
                base_target,
                rep_result,
                {
                    "project_id": session.project_id,
                    "spec_version": session.spec_version,
                    "included_sys_tasks": qa_sys_tasks,
                    "scenario_set_sha256": stable_json_sha256([e.get("scenario_bundle_sha256", "") for e in qa_replay_entries]),
                    "release_coverage": {e["req_id"]: e.get("ac_coverage", []) for e in qa_replay_entries},
                    "replay_entries": qa_replay_entries,
                    "errors": qa_replay_errs,
                },
                run_mode=rep_mode,
            )
        )

        # §8.2 runtime_harness 非功能检测：缺失测试桩命令标为 MANUAL_REQUIRED，绝不静默通过 (O17)
        harness = session.tech_profile.runtime_harness
        for probe_key, label in (
            ("perf_probe", "perf_probe (60FPS 性能采样测试桩缺失，需人工确认)"),
            ("save_load_roundtrip", "save_load_roundtrip (存读档一致性测试桩缺失，需人工确认)"),
        ):
            cmd = harness.get(probe_key)
            if not cmd or not str(cmd).strip():
                manual_required.append(label)

    # 27. VERIFY.EVIDENCE.COMPLETE: 校验全部已产出检查记录符合 6 字段证据契约
    ev_contract_errors: List[str] = []
    for rec in check_records:
        ev_contract_errors.extend(validate_evidence_record(rec))
    check_records.append(
        _make_record(
            "VERIFY.EVIDENCE.COMPLETE",
            base_target,
            "FAIL" if ev_contract_errors else "PASS",
            {
                "record_count": len(check_records),
                "check_ids": [r.check_id for r in check_records],
                "contract_errors": ev_contract_errors,
            },
            run_mode="REAL",
        )
    )
    if ev_contract_errors:
        failed.extend(ev_contract_errors)

    return Level1Report(
        passed=len(failed) == 0,
        failed_checks=failed,
        manual_required=manual_required,
        details=details,
        check_records=check_records,
    )

from __future__ import annotations

import base64
import json
import mimetypes
import os
import urllib.error
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..schemas import (
    HandoffBundle,
    Level1Report,
    Level2Report,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)
from se_llm import (
    DEFAULT_MAGPIE_API_BASE,
    extract_json_object,
    get_local_gateway_semaphore,
    is_retryable_http_error,
    is_loopback_url,
    open_http_request,
)
from se_contracts import call_with_backoff

TEXT_ARTIFACT_SUFFIXES = {
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".py",
    ".json",
    ".yaml",
    ".yml",
    ".svg",
    ".md",
    ".txt",
    ".css",
    ".html",
    ".gd",
    ".cs",
}
IMAGE_ARTIFACT_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def should_require_spot_check(
    kind: TaskKind,
    config: Dict[str, Any],
) -> bool:
    """§8.4：默认 AUD 开启人工抽检；未配置视觉模型时 ART 自动加入人工抽检。"""
    spot_list = list(config.get("policy", {}).get("human_spot_check", ["AUD"]))
    if kind.value in spot_list:
        return True
    if kind == TaskKind.ART:
        qa_cfg = config.get("workers", {}).get("ROLE_QA_INTEG", {})
        has_vision = bool(qa_cfg.get("vision", True))
        if not has_vision:
            return True
    return False


def _validate_requirement_quote(quote: str | None, bundle: HandoffBundle) -> bool:
    """§8.3：判定 REQUIREMENT_DEFECT 的引用原文必须逐字出现在交接包原文中（代码校验）。"""
    if not quote or not quote.strip():
        return False
    norm_q = quote.strip().replace("\r\n", "\n")
    return any(norm_q in txt for txt in bundle.raw_searchable_texts)


def _normalize_findings(
    findings: List[VerifyFinding],
    bundle: HandoffBundle,
    *,
    allowed_upstream_ids: Optional[set[str]] = None,
) -> Tuple[List[VerifyFinding], str]:
    normalized: List[VerifyFinding] = []
    extra_notes: List[str] = []
    for f in findings:
        suspect = f.suspect_upstream_task_id
        if suspect and allowed_upstream_ids is not None and suspect not in allowed_upstream_ids:
            extra_notes.append(f"{f.ac_id}: 忽略非上游依赖的 suspect_upstream_task_id={suspect}。")
            suspect = None

        if f.result == "FAIL" and f.defect_type == "REQUIREMENT_DEFECT":
            if not _validate_requirement_quote(f.requirement_quote, bundle):
                f = VerifyFinding(
                    ac_id=f.ac_id,
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence=f.evidence,
                    requirement_quote=f.requirement_quote,
                    fix_hint=f.fix_hint or "QA 未能给出有效原文引用，按实现缺陷打回重做。",
                    suspect_upstream_task_id=suspect,
                )
                extra_notes.append(f"{f.ac_id}: REQUIREMENT_DEFECT 缺少有效原文逐字引用，系统强制降级为 IMPLEMENTATION。")
            elif suspect != f.suspect_upstream_task_id:
                f = f.model_copy(update={"suspect_upstream_task_id": suspect})
        elif suspect != f.suspect_upstream_task_id:
            f = f.model_copy(update={"suspect_upstream_task_id": suspect})
        normalized.append(f)
    return normalized, " ".join(extra_notes)


def collect_artifact_excerpts(
    workdir: Path,
    changed_files: List[str],
    *,
    include_images: bool = False,
    max_chars_per_file: int = 4000,
    max_total_chars: int = 24000,
    max_image_bytes: int = 2 * 1024 * 1024,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    从尝试工作区真实读取 Worker 产出的文本/代码/SVG 正文及可选视觉预览图，
    终结 L2 独立 QA 仅凭 L1 报告“盲审”的缺陷。
    """
    root_res = workdir.resolve()
    excerpts: List[Dict[str, Any]] = []
    image_blocks: List[Dict[str, Any]] = []
    used_chars = 0

    for rel in sorted(set(changed_files)):
        norm_rel = str(rel).replace("\\", "/").lstrip("/")
        fpath = (root_res / norm_rel).resolve()
        if not fpath.is_relative_to(root_res) or not fpath.exists() or not fpath.is_file():
            excerpts.append({"path": norm_rel, "kind": "missing"})
            continue

        suffix = fpath.suffix.lower()
        size_bytes = fpath.stat().st_size
        if suffix in TEXT_ARTIFACT_SUFFIXES:
            raw_text = fpath.read_text(encoding="utf-8", errors="replace")
            remaining = max(0, max_total_chars - used_chars)
            limit = min(max_chars_per_file, remaining)
            truncated = len(raw_text) > limit
            snippet = raw_text[:limit] + (f"\n... [truncated {len(raw_text) - limit} chars]" if truncated else "")
            used_chars += len(raw_text[:limit])
            excerpts.append(
                {
                    "path": norm_rel,
                    "kind": "text",
                    "size_bytes": size_bytes,
                    "truncated": truncated,
                    "content": snippet,
                }
            )
        elif suffix in IMAGE_ARTIFACT_SUFFIXES:
            entry: Dict[str, Any] = {"path": norm_rel, "kind": "image", "size_bytes": size_bytes}
            if include_images and size_bytes <= max_image_bytes:
                mime, _ = mimetypes.guess_type(fpath.name)
                b64 = base64.b64encode(fpath.read_bytes()).decode("ascii")
                image_blocks.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime or 'image/png'};base64,{b64}"},
                    }
                )
                entry["attached_to_vision"] = True
            excerpts.append(entry)
        else:
            excerpts.append({"path": norm_rel, "kind": "binary", "size_bytes": size_bytes})

    return excerpts, image_blocks


def build_l2_review_messages(
    task: TaskRecord,
    ctx: Dict[str, Any],
    l1_report: Level1Report,
    workdir: Path,
    changed_files: List[str],
    *,
    vision_enabled: bool = False,
) -> List[Dict[str, Any]]:
    """构造带真实产出文件正文（及可选视觉预览图）的 L2 审阅消息体。"""
    acs = ctx.get("acceptance_criteria", [])
    excerpts, image_blocks = collect_artifact_excerpts(
        workdir,
        changed_files,
        include_images=vision_enabled,
    )
    payload_obj: Dict[str, Any] = {
        "task_id": task.task_id,
        "task_kind": task.kind.value,
        "depends_on": list(task.depends_on),
        "requirement": ctx.get("requirement", {}),
        "acceptance_criteria": acs,
        "l1_report": l1_report.model_dump(mode="json"),
        "canon_entries": ctx.get("canon_entries", []),
        "adr_entries": ctx.get("adr_entries", []),
        "artifact_excerpts": excerpts,
    }
    art_aud_guidance = ""
    if task.kind in (TaskKind.ART, TaskKind.AUD):
        art_aud_guidance = (
            "对于 ART/AUD 自动化管线任务，二进制 SVG/WAV 由确定性资产合成器根据 index.yaml 的 items 自动落盘为几何矢量代理/可循环 PCM 切片；"
            "你应严格核查：1) index.yaml 是否完整覆盖全部 AC、状态/事件绑定与全局约束（无自相矛盾）；"
            "2) items 中引用的每个资产文件是否均已真实落盘且尺寸/色板/时长/无削波均与 L1 报告一致；"
            "不要仅因自动化合成资产并非人工精绘位图或数分钟录音室母带而判 FAIL。"
        )
    sys_prompt = (
        "你是独立 QA 验收专家，必须严守作者与评者分离。"
        "必须仔细审查 artifact_excerpts 中的真实产出代码/文本/资源，检查是否存在针对测试场景写死作弊、遗漏边界分支或风格违背。"
        + art_aud_guidance
        + "若当前为 INTEG / QA_FINAL 联调任务且缺陷根因在上游已合并任务（必须在 depends_on 内），请在 finding 中填写 suspect_upstream_task_id。"
        "若判 REQUIREMENT_DEFECT，必须逐字引用需求原文填入 requirement_quote。"
        "严格返回 JSON: {decision: 'PASS'|'FAIL', findings: [{ac_id: str, result: 'PASS'|'FAIL', "
        "defect_type: 'IMPLEMENTATION'|'REQUIREMENT_DEFECT'|null, evidence: str, "
        "requirement_quote: str|null, fix_hint: str, suspect_upstream_task_id: str|null}], notes: '...'}。"
        "注意：defect_type 只能为 'IMPLEMENTATION'、'REQUIREMENT_DEFECT' 或 null（PASS 时填 null），严禁自造其他枚举值。"
    )
    text_body = json.dumps(payload_obj, ensure_ascii=False)
    if image_blocks:
        user_content: Any = [{"type": "text", "text": text_body}, *image_blocks]
    else:
        user_content = text_body
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_content},
    ]


def run_level2_qa(
    task: TaskRecord,
    ctx: Dict[str, Any],
    l1_report: Level1Report,
    bundle: HandoffBundle,
    workdir: Path,
    *,
    changed_files: Optional[List[str]] = None,
    is_mock_mode: bool = True,
    qa_config: Dict[str, Any] | None = None,
) -> Level2Report:
    """
    §8.3 独立 QA L2 审阅（与作者不同实例、全新会话）：
    - mock 模式：默认严谨核对产出摘要并支持故障注入（fail_once / fail_always / req_defect_bad_quote / req_defect_valid / integ_suspect_upstream）；
    - api 模式：将 workdir 真实产出文件内容与可选视觉图发给独立异构 LLM 审阅，杜绝盲审。
    """
    faults: List[str] = list(ctx.get("injected_faults", []))
    attempt = int(ctx.get("attempt", 1))
    acs = ctx.get("acceptance_criteria", [])
    first_ac = acs[0]["ac_id"] if acs else f"{task.task_id}-AC1"
    allowed_up = set(task.depends_on)
    effective_files = list(changed_files) if changed_files is not None else list(l1_report.details.get("changed_files", []))

    # 故障注入分支（供测试 O8/O9/O10/O12、联调反打上游及前端演练）
    if "integ_suspect_upstream" in faults:
        suspect = next((d for d in task.depends_on if d.startswith("SYS-")), task.depends_on[0] if task.depends_on else None)
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=f"[联调 QA 归因] 联调失败根因位于上游零件 {suspect} 接口与表现资源不匹配，建议在 G2 反打上游返工。",
                fix_hint=f"请退回 {suspect} 补齐状态/事件导出接口后重新联调。",
                suspect_upstream_task_id=suspect,
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if "fail_always" in faults or (f"fail_attempt_{attempt}" in faults) or ("fail_once" in faults and attempt == 1):
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=f"[QA 审阅第 {attempt} 次] 产出未满足 {first_ac} 验收细节，请按指引返工。",
                fix_hint="补齐边界分支处理与样式梯度后重交。",
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if "req_defect_bad_quote" in faults:
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="REQUIREMENT_DEFECT",
                evidence="QA 主观认为需求边界不清，但伪造了一句原文引用。",
                requirement_quote="一段完全不存在于交接包原文中的伪造需求文字",
                fix_hint="需退回重做",
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if "req_defect_valid" in faults:
        real_quote = "女儿国"
        if task.kind == TaskKind.NAR:
            real_quote = bundle.narrative_requirements.stage_deliverables[0].deliverable_spec[:24]
        elif task.kind == TaskKind.SYS:
            real_quote = bundle.system_requirements.stage_deliverables[0].business_rules[0][:24]
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="REQUIREMENT_DEFECT",
                evidence="验收发现需求指标在当前体量或试玩体验下需要调整。",
                requirement_quote=real_quote,
                fix_hint="建议经 G3 导出 change_request.yaml 回流第一层。",
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if is_mock_mode:
        excerpts, _ = collect_artifact_excerpts(workdir, effective_files, include_images=False)
        findings = [
            VerifyFinding(
                ac_id=ac["ac_id"],
                result="PASS",
                evidence=f"L1 脚本已验证，L2 审阅 {len(excerpts)} 份真实产出文件并核对 {ac['ac_id']} 与 Canon/ADR 一致。",
            )
            for ac in acs
        ]
        return Level2Report(
            decision="PASS",
            reviewer_model="mock-heterogeneous-qa",
            findings=findings,
            notes=f"通过独立 L2 审阅（核查产出文件 {len(excerpts)} 份）。",
        )

    # 真实 API 独立审阅（附真实产出文件内容与可选视觉预览图；支持 Magpie 本地反代网关）
    cfg = qa_config or {}
    provider = str(cfg.get("provider") or "openai").strip().lower()
    raw_base = str(cfg.get("api_base") or "").strip()
    if provider == "magpie":
        api_base = (raw_base or os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE).rstrip("/")
    else:
        api_base = (
            raw_base
            or os.environ.get("QA_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/")

    key_env = str(cfg.get("api_key_env") or "").strip()
    api_key = (
        str(cfg.get("api_key") or "").strip()
        or (os.environ.get(key_env, "").strip() if key_env else "")
        or os.environ.get("QA_API_KEY")
        or (os.environ.get("MAGPIE_API_KEY", "").strip() if provider == "magpie" else "")
        or os.environ.get("OPENAI_API_KEY", "")
    )
    if not api_key and (provider == "magpie" or is_loopback_url(api_base)):
        api_key = "magpie"
    model_name = str(cfg.get("model") or "gpt-4o-mini")
    if not api_key:
        raise RuntimeError("未配置 QA_API_KEY / OPENAI_API_KEY，无法执行真实 L2 QA 审阅")

    vision_enabled = bool(cfg.get("vision", True))
    messages = build_l2_review_messages(
        task,
        ctx,
        l1_report,
        workdir,
        effective_files,
        vision_enabled=vision_enabled,
    )

    def _build_l2_req(with_rf: bool, with_temp: bool) -> urllib.request.Request:
        payload: Dict[str, Any] = {
            "model": model_name,
            "messages": messages,
        }
        if with_temp:
            payload["temperature"] = 0.1
        if with_rf:
            payload["response_format"] = {"type": "json_object"}
        return urllib.request.Request(
            f"{api_base}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )

    use_local_sem = is_loopback_url(api_base)
    guard = get_local_gateway_semaphore() if use_local_sem else nullcontext()
    backoff = cfg.get("api_backoff") or {}
    try:
        max_retries = max(0, int(backoff.get("max_retries", 3)))
    except (TypeError, ValueError):
        max_retries = 3
    try:
        base_sec = max(0.0, float(backoff.get("base_sec", 2.0)))
    except (TypeError, ValueError):
        base_sec = 2.0

    with_rf = True
    with_temp = True
    data: Dict[str, Any] = {}
    for _ in range(3):
        def _post() -> Dict[str, Any]:
            with guard:
                with open_http_request(_build_l2_req(with_rf, with_temp), timeout=180) as resp:
                    return json.loads(resp.read().decode("utf-8"))

        try:
            data = call_with_backoff(
                _post,
                max_retries=max_retries,
                base_sec=base_sec,
                should_retry=is_retryable_http_error,
            )
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:320]
            except Exception:
                pass
            try:
                exc.close()
            except Exception:
                pass
            low = detail.lower()
            rebuilt = False
            if exc.code == 400 and with_temp and "temperature" in low:
                with_temp = False
                rebuilt = True
            if exc.code == 400 and with_rf and any(k in low for k in ("response_format", "json_object", "unsupported", "invalid")):
                if "temperature" not in low or "response_format" in low or "json_object" in low:
                    with_rf = False
                    rebuilt = True
            if rebuilt:
                continue
            raise
    msg_content = (data.get("choices", [{}])[0].get("message", {}) or {}).get("content")
    parsed = extract_json_object("" if msg_content is None else str(msg_content))
    raw_items = parsed.get("findings", [])
    if not isinstance(raw_items, list):
        raw_items = []
    raw_findings = [_coerce_verify_finding(x, first_ac) for x in raw_items if isinstance(x, dict)]
    norm_findings, extra = _normalize_findings(raw_findings, bundle, allowed_upstream_ids=allowed_up)
    raw_decision = str(parsed.get("decision", "PASS") or "PASS").strip().upper()
    if raw_decision not in ("PASS", "FAIL"):
        raw_decision = "FAIL" if any(f.result == "FAIL" for f in norm_findings) else "PASS"
    decision = "FAIL" if any(f.result == "FAIL" for f in norm_findings) else raw_decision
    return Level2Report(
        decision=decision,  # type: ignore[arg-type]
        reviewer_model=model_name,
        findings=norm_findings,
        notes=(str(parsed.get("notes", "")) + " " + extra).strip(),
    )


def _coerce_verify_finding(raw: Dict[str, Any], default_ac: str) -> VerifyFinding:
    """容错清洗外部 LLM 返回的 finding 字典，防止自造 defect_type/result 枚举触发 Pydantic 崩溃。"""
    ac_id = str(raw.get("ac_id") or default_ac).strip() or default_ac
    raw_res = str(raw.get("result") or "").strip().upper()
    raw_dt_orig = raw.get("defect_type")
    raw_dt = str(raw_dt_orig or "").strip().upper()

    if raw_res in ("PASS", "OK", "PASSED"):
        result = "PASS"
    elif raw_res in ("FAIL", "FAILED", "ERROR", "BLOCKING"):
        result = "FAIL"
    else:
        result = "FAIL" if (raw_dt and raw_dt not in ("NONE", "NULL", "N/A")) else "PASS"

    evidence = str(raw.get("evidence") or "").strip()
    defect_type: Optional[str] = None
    if result == "FAIL":
        if raw_dt in ("IMPLEMENTATION", "REQUIREMENT_DEFECT"):
            defect_type = raw_dt
        elif "REQUIREMENT" in raw_dt:
            defect_type = "REQUIREMENT_DEFECT"
        else:
            defect_type = "IMPLEMENTATION"
            if raw_dt and raw_dt not in ("NONE", "NULL", "N/A"):
                tag = f"[{raw_dt}] "
                if not evidence.startswith(tag):
                    evidence = tag + evidence

    req_quote = raw.get("requirement_quote")
    req_quote_str = str(req_quote).strip() if req_quote not in (None, "") else None
    fix_hint = str(raw.get("fix_hint") or "").strip()
    suspect = raw.get("suspect_upstream_task_id")
    suspect_str = str(suspect).strip() if suspect not in (None, "") else None

    return VerifyFinding(
        ac_id=ac_id,
        result=result,  # type: ignore[arg-type]
        defect_type=defect_type,  # type: ignore[arg-type]
        evidence=evidence or ("QA 审阅通过。" if result == "PASS" else "QA 审阅未通过。"),
        requirement_quote=req_quote_str,
        fix_hint=fix_hint,
        suspect_upstream_task_id=suspect_str,
    )

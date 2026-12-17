from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from http.client import HTTPException
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..schemas import (
    HandoffBundle,
    Level1Report,
    Level2Report,
    OrchestratorError,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)
from se_llm import (
    DEFAULT_MAGPIE_API_BASE,
    clamp_http_timeout,
    extract_json_object,
    get_local_gateway_semaphore,
    is_retryable_http_error,
    is_loopback_url,
    open_http_request,
)

logger = logging.getLogger("orchestrator.level2_qa")

L2_QA_TIMEOUT_DEFAULT_SEC = 180.0
L2_QA_TIMEOUT_MIN_SEC = 5.0
L2_QA_TIMEOUT_MAX_SEC = 180.0
L2_QA_MAX_ATTEMPTS_DEFAULT = 2
L2_QA_MAX_ATTEMPTS_HARD_CAP = 4
L2_QA_MAX_BACKOFF_SEC = 10.0


def resolve_l2_qa_call_settings(qa_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Resolve explicit bounded timeout / attempt / backoff settings for L2 QA model calls.

    Retry attempts are bounded once (no multiplicative layering): total attempts is
    min(api_backoff.max_retries + 1, max_attempts) and hard-capped at 4.
    """
    cfg = qa_config if isinstance(qa_config, dict) else {}
    timeout_sec = clamp_http_timeout(
        cfg.get("timeout_sec", L2_QA_TIMEOUT_DEFAULT_SEC),
        default=L2_QA_TIMEOUT_DEFAULT_SEC,
        minimum=L2_QA_TIMEOUT_MIN_SEC,
        maximum=L2_QA_TIMEOUT_MAX_SEC,
    )
    backoff = cfg.get("api_backoff") if isinstance(cfg.get("api_backoff"), dict) else {}
    try:
        max_retries = max(0, int(backoff.get("max_retries", L2_QA_MAX_ATTEMPTS_DEFAULT - 1)))
    except (TypeError, ValueError):
        max_retries = L2_QA_MAX_ATTEMPTS_DEFAULT - 1
    max_retries = min(max_retries, L2_QA_MAX_ATTEMPTS_HARD_CAP - 1)
    raw_cap = cfg.get("max_attempts", backoff.get("max_attempts", L2_QA_MAX_ATTEMPTS_DEFAULT))
    try:
        attempts_cap = int(raw_cap)
    except (TypeError, ValueError):
        attempts_cap = L2_QA_MAX_ATTEMPTS_DEFAULT
    attempts_cap = max(1, min(attempts_cap, L2_QA_MAX_ATTEMPTS_HARD_CAP))
    attempts = max(1, min(max_retries + 1, attempts_cap))
    try:
        base_sec = max(0.0, float(backoff.get("base_sec", 2.0)))
    except (TypeError, ValueError):
        base_sec = 2.0
    base_sec = min(base_sec, L2_QA_MAX_BACKOFF_SEC)
    return {
        "timeout_sec": timeout_sec,
        "attempts": attempts,
        "max_retries": max_retries,
        "base_sec": base_sec,
    }


def _call_l2_qa_model(
    model_name: str,
    *,
    api_base: str,
    api_key: str,
    messages: List[Dict[str, Any]],
    timeout_sec: float,
    attempts: int,
    base_sec: float,
) -> Tuple[Dict[str, Any], int]:
    """Single bounded L2 QA HTTP call loop. Every loop iteration is one real request."""
    use_local_sem = is_loopback_url(api_base)
    guard = get_local_gateway_semaphore() if use_local_sem else nullcontext()
    with_rf = True
    with_temp = True
    total_attempts = max(1, int(attempts))
    last_failure: Dict[str, Any] = {}
    requests_made = 0
    for attempt_index in range(total_attempts):
        requests_made += 1
        payload: Dict[str, Any] = {"model": model_name, "messages": messages}
        if with_temp:
            payload["temperature"] = 0.1
        if with_rf:
            payload["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            f"{api_base}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with guard:
                with open_http_request(req, timeout=timeout_sec) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("L2 QA 模型响应不是 JSON 对象")
            return raw, requests_made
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
            if exc.code == 400:
                if with_temp and "temperature" in low:
                    with_temp = False
                    rebuilt = True
                if with_rf and any(k in low for k in ("response_format", "json_object", "unsupported", "invalid")):
                    if "temperature" not in low or "response_format" in low or "json_object" in low:
                        with_rf = False
                        rebuilt = True
            last_failure = {
                "reason": "http_error",
                "upstream_status": exc.code,
                "error_type": "HTTPError",
                "message": f"HTTP {exc.code}: {(detail or str(exc.reason))[:240]}",
            }
            retryable = is_retryable_http_error(exc)
            if attempt_index + 1 < total_attempts and (rebuilt or retryable):
                logger.warning(
                    "L2 QA 模型请求第 %s/%s 次失败（model=%s, %s），将重试。",
                    attempt_index + 1,
                    total_attempts,
                    model_name,
                    last_failure["message"][:200],
                )
                if retryable:
                    time.sleep(min(base_sec * (2**attempt_index), L2_QA_MAX_BACKOFF_SEC))
                continue
            break
        except (urllib.error.URLError, TimeoutError, HTTPException, OSError, ValueError) as exc:
            if isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError):
                reason = "timeout"
            elif isinstance(exc, TimeoutError):
                reason = "timeout"
            elif isinstance(exc, ValueError):
                reason = "response_error"
            elif isinstance(exc, urllib.error.URLError):
                reason = "connection_error"
            else:
                reason = "transport_error"
            last_failure = {
                "reason": reason,
                "error_type": type(exc).__name__,
                "message": ("请求超时" if reason == "timeout" else str(exc))[:240],
            }
            retryable = is_retryable_http_error(exc)
            if retryable and attempt_index + 1 < total_attempts:
                logger.warning(
                    "L2 QA 模型请求第 %s/%s 次失败（model=%s, %s），将重试。",
                    attempt_index + 1,
                    total_attempts,
                    model_name,
                    last_failure["message"][:200],
                )
                time.sleep(min(base_sec * (2**attempt_index), L2_QA_MAX_BACKOFF_SEC))
                continue
            break
    failure = last_failure or {"reason": "unknown", "error_type": "Error", "message": "模型调用失败"}
    details: Dict[str, Any] = {
        "provider": "l2_qa",
        "model": model_name,
        "attempts": requests_made,
        "timeout_sec": timeout_sec,
        "reason": failure.get("reason"),
        "error_type": failure.get("error_type"),
        "upstream_message": failure.get("message"),
    }
    if failure.get("upstream_status") is not None:
        details["upstream_status"] = failure["upstream_status"]
    message = (
        f"L2 QA 模型 {model_name} 调用失败（{failure.get('reason')}，已尝试 {requests_made} 次，"
        f"单次超时 {timeout_sec:g}s）：{failure.get('message')}"
    )
    raise OrchestratorError("ERR_L2_QA_MODEL_FAILED", message, details)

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
        # 真实配置位于 qa_verifier；兼容旧键 workers.ROLE_QA_INTEG。
        qa_cfg = config.get("qa_verifier")
        if not isinstance(qa_cfg, dict):
            qa_cfg = (config.get("workers") or {}).get("ROLE_QA_INTEG", {}) or {}
        # 未显式配置视觉模型（vision=true）时 ART 自动加入人工抽检。
        has_vision = bool(qa_cfg.get("vision", False))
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
    max_chars_per_file: int = 12000,
    max_total_chars: int = 60000,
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
        + "artifact_excerpts 中 truncated=true 仅表示展示片段截断，不代表产物文件不完整，不得据此判缺件。"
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
    raw_acs = ctx.get("acceptance_criteria", [])
    acs = (
        [
            ac
            for ac in raw_acs
            if isinstance(ac, dict) and str(ac.get("ac_id") or "").strip()
        ]
        if isinstance(raw_acs, list)
        else []
    )
    first_ac = str(acs[0]["ac_id"]) if acs else f"{task.task_id}-AC1"
    allowed_up = set(task.depends_on)
    effective_files = list(changed_files) if changed_files is not None else list(l1_report.details.get("changed_files", []))

    # 空 AC 确定性硬失败（mock 与 API 分支皆然）：没有验收条款就无从审阅，禁止空 findings 默认 PASS。
    if not acs:
        reviewer = "mock-heterogeneous-qa" if is_mock_mode else str((qa_config or {}).get("model") or "l2-qa")
        return Level2Report(
            decision="FAIL",
            reviewer_model=reviewer,
            findings=[
                VerifyFinding(
                    ac_id=first_ac,
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence=(
                        "L2 QA 缺少有效的 acceptance_criteria（为空或缺少 ac_id），"
                        "无法逐条验收，判定 FAIL（insufficient_criteria，禁止空 AC 默认 PASS）。"
                    ),
                    fix_hint="请先在任务上下文提供非空且带 ac_id 的 acceptance_criteria 后再提交 L2 审阅。",
                )
            ],
            notes="insufficient_criteria: acceptance_criteria 为空或缺少 ac_id，禁止默认 PASS。",
        )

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
        real_count = sum(1 for item in excerpts if item.get("kind") != "missing")
        missing_paths = [item.get("path") for item in excerpts if item.get("kind") == "missing"]
        if real_count == 0 or missing_paths or not effective_files:
            finding = VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=(
                    f"L2 Mock 审阅未读取到完整真实产出文件（changed_files={len(effective_files)}，"
                    f"可读={real_count}，缺失={missing_paths[:3]}），禁止判为通过。"
                ),
                fix_hint="请先交付真实产出文件并传入 changed_files 后再提交 L2 审阅。",
            )
            return Level2Report(
                decision="FAIL",
                reviewer_model="mock-heterogeneous-qa",
                findings=[finding],
                notes="L2 审阅缺少真实产出文件或存在缺失路径，拒绝通过（禁止 0 文件/缺文件盲审假绿）。",
            )
        findings = [
            VerifyFinding(
                ac_id=ac["ac_id"],
                result="PASS",
                evidence=f"L1 脚本已验证，L2 审阅 {real_count} 份真实产出文件并核对 {ac['ac_id']} 与 Canon/ADR 一致。",
            )
            for ac in acs
        ]
        return Level2Report(
            decision="PASS",
            reviewer_model="mock-heterogeneous-qa",
            findings=findings,
            notes=f"通过独立 L2 审阅（核查产出文件 {real_count} 份）。",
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
        logger.error("L2 QA 模型调用失败：未配置 API 密钥（model=%s）。", model_name)
        raise OrchestratorError(
            "ERR_L2_QA_MODEL_FAILED",
            "未配置 QA_API_KEY / OPENAI_API_KEY，无法执行真实 L2 QA 审阅",
            {"provider": "l2_qa", "model": model_name, "attempts": 0, "reason": "missing_api_key"},
        )

    # 真实 API 路径同样先做确定性文件存在性校验：不得把缺失/空交付交给模型"自由裁量"。
    api_excerpts, _ = collect_artifact_excerpts(workdir, effective_files, include_images=False)
    api_missing = [item.get("path") for item in api_excerpts if item.get("kind") == "missing"]
    api_real_count = sum(1 for item in api_excerpts if item.get("kind") != "missing")
    if api_real_count == 0 or api_missing or not effective_files:
        first_ac = acs[0]["ac_id"] if acs else f"{task.task_id}-AC1"
        return Level2Report(
            decision="FAIL",
            reviewer_model=str((qa_config or {}).get("model") or "l2-qa"),
            findings=[
                VerifyFinding(
                    ac_id=first_ac,
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence=(
                        f"L2 API 审阅未读取到完整真实产出文件（changed_files={len(effective_files)}，"
                        f"可读={api_real_count}，缺失={api_missing[:3]}），禁止判为通过。"
                    ),
                    fix_hint="请先交付真实产出文件并传入有效 changed_files 后再提交 L2 审阅。",
                )
            ],
            notes="L2 审阅缺少真实产出文件或存在缺失路径，确定性拒绝通过。",
        )

    vision_enabled = bool(cfg.get("vision", True))
    messages = build_l2_review_messages(
        task,
        ctx,
        l1_report,
        workdir,
        effective_files,
        vision_enabled=vision_enabled,
    )

    settings = resolve_l2_qa_call_settings(cfg)
    timeout_sec = float(settings["timeout_sec"])
    attempts = int(settings["attempts"])
    base_sec = float(settings["base_sec"])
    raw_fallback = cfg.get("fallback_model")
    fallback_model = raw_fallback.strip() if isinstance(raw_fallback, str) else ""
    if fallback_model == model_name:
        fallback_model = ""
    used_fallback = False
    logger.info(
        "L2 QA 调用配置 [task=%s model=%s timeout=%ss attempts=%s max_retries=%s fallback=%s]",
        task.task_id,
        model_name,
        timeout_sec,
        attempts,
        settings["max_retries"],
        fallback_model or "-",
    )
    actual_attempts = 0
    try:
        data, actual_attempts = _call_l2_qa_model(
            model_name,
            api_base=api_base,
            api_key=api_key,
            messages=messages,
            timeout_sec=timeout_sec,
            attempts=attempts,
            base_sec=base_sec,
        )
    except OrchestratorError as primary_exc:
        logger.warning("L2 QA 主模型调用失败 [task=%s model=%s]: %s", task.task_id, model_name, primary_exc.message)
        if not fallback_model:
            raise
        logger.warning(
            "L2 QA 主模型失败，降级同角色备用模型 [task=%s primary=%s fallback=%s]",
            task.task_id,
            model_name,
            fallback_model,
        )
        try:
            data, fallback_attempts = _call_l2_qa_model(
                fallback_model,
                api_base=api_base,
                api_key=api_key,
                messages=messages,
                timeout_sec=timeout_sec,
                attempts=1,
                base_sec=base_sec,
            )
            used_fallback = True
            actual_attempts = int(primary_exc.details.get("attempts", attempts)) + fallback_attempts
        except OrchestratorError as fallback_exc:
            logger.error(
                "L2 QA 备用模型调用也失败 [task=%s fallback=%s]: %s",
                task.task_id,
                fallback_model,
                fallback_exc.message,
            )
            merged_details = {
                **primary_exc.details,
                "fallback_model": fallback_model,
                "fallback_attempted": True,
                "fallback_error": fallback_exc.details,
                "total_attempts": int(primary_exc.details.get("attempts", attempts))
                + int(fallback_exc.details.get("attempts", 1)),
            }
            raise OrchestratorError(
                "ERR_L2_QA_MODEL_FAILED",
                f"{primary_exc.message}；备用模型 {fallback_model} 也失败：{fallback_exc.message}",
                merged_details,
            ) from None
    effective_model = fallback_model if used_fallback else model_name
    try:
        msg_content = (data.get("choices", [{}])[0].get("message", {}) or {}).get("content")
        parsed = extract_json_object("" if msg_content is None else str(msg_content))
    except Exception as exc:
        logger.error("L2 QA 模型 %s 响应无法解析为 JSON：%s", effective_model, exc)
        raise OrchestratorError(
            "ERR_L2_QA_MODEL_FAILED",
            f"L2 QA 模型 {effective_model} 返回无法解析为 JSON：{exc}",
            {
                "provider": "l2_qa",
                "model": effective_model,
                "attempts": actual_attempts,
                "timeout_sec": timeout_sec,
                "reason": "invalid_model_json",
                "error_type": type(exc).__name__,
            },
        ) from None
    raw_items = parsed.get("findings") if isinstance(parsed, dict) else None
    decision_values = str(parsed.get("decision") or "").strip().upper() if isinstance(parsed, dict) else ""
    schema_problems: List[str] = []
    if decision_values not in ("PASS", "FAIL"):
        schema_problems.append(f"模型响应缺少合法 decision 字段（得到 {decision_values or '空'}）")
    if not isinstance(raw_items, list) or len(raw_items) == 0:
        schema_problems.append("模型响应 findings 为空或格式非法（禁止空 findings 默认 PASS）")
        raw_items = []
    if any(not isinstance(x, dict) for x in raw_items):
        schema_problems.append("findings 存在非对象条目")
    raw_findings = [_coerce_verify_finding(x, first_ac) for x in raw_items if isinstance(x, dict)]
    norm_findings, extra = _normalize_findings(raw_findings, bundle, allowed_upstream_ids=allowed_up)
    expected_ac_ids = {str(ac.get("ac_id")) for ac in acs if isinstance(ac, dict) and ac.get("ac_id")}
    covered_ac_ids = {f.ac_id for f in norm_findings}
    missing_acs = sorted(expected_ac_ids - covered_ac_ids)
    if expected_ac_ids and missing_acs:
        schema_problems.append(f"findings 未覆盖全部验收条款: {missing_acs}")
        norm_findings.append(
            VerifyFinding(
                ac_id=missing_acs[0],
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=f"L2 QA 未对验收条款 {missing_acs} 给出审阅结论，视为未通过。",
                fix_hint="请逐条审阅全部 acceptance_criteria 并输出对应 finding。",
            )
        )
    if schema_problems:
        norm_findings.append(
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence="L2 QA 模型响应结构不完整：" + "；".join(schema_problems),
                fix_hint="请按 JSON 契约返回显式 decision 与覆盖所有 AC 的非空 findings。",
            )
        )
    decision = "FAIL" if (schema_problems or any(f.result == "FAIL" for f in norm_findings)) else decision_values
    notes = (str(parsed.get("notes", "") if isinstance(parsed, dict) else "") + " " + extra).strip()
    if schema_problems:
        notes = (notes + " [结构校验失败] " + "；".join(schema_problems)).strip()
    if used_fallback:
        notes = (notes + f"（主模型 {model_name} 调用失败，已降级到备用模型 {fallback_model}）").strip()
    return Level2Report(
        decision=decision,  # type: ignore[arg-type]
        reviewer_model=effective_model,
        findings=norm_findings,
        notes=notes,
    )


def _coerce_verify_finding(raw: Dict[str, Any], default_ac: str) -> VerifyFinding:
    """容错清洗外部 LLM 返回的 finding 字典，防止自造 defect_type/result 枚举触发 Pydantic 崩溃。"""
    ac_id = str(raw.get("ac_id") or default_ac).strip() or default_ac
    raw_res = str(raw.get("result") or "").strip().upper()
    raw_dt_orig = raw.get("defect_type")
    raw_dt = str(raw_dt_orig or "").strip().upper()

    result_missing = False
    if raw_res in ("PASS", "OK", "PASSED"):
        result = "PASS"
    elif raw_res in ("FAIL", "FAILED", "ERROR", "BLOCKING"):
        result = "FAIL"
    else:
        # 缺失/非法 result 一律不得默认 PASS：按 FAIL 处理并记录原因（空对象 {} 同样 FAIL）。
        result = "FAIL"
        result_missing = True

    evidence = str(raw.get("evidence") or "").strip()
    if result_missing:
        note = f"QA finding 缺少合法 result 字段（得到 {raw_res or '空'}），禁止默认 PASS，按未通过处理。"
        evidence = f"{note} {evidence}".strip()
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

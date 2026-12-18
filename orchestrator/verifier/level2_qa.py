from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import re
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
    # 与 L3 一致：真实测评走 magpie 路由组时，必须抑制无边界推理并给足输出预算，
    # 否则 deepseek-v4-pro 等推理模型会在 QA 大上下文下长时间只产 reasoning 直至超时。
    with_effort = True
    with_max_tokens = True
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
        if with_effort:
            payload["reasoning_effort"] = os.environ.get("SE_L2_QA_REASONING_EFFORT", "none")
        if with_max_tokens:
            payload["max_tokens"] = int(os.environ.get("SE_L2_QA_MAX_TOKENS", "32768") or 32768)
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
                if with_effort and "reasoning_effort" in low:
                    with_effort = False
                    rebuilt = True
                if with_max_tokens and "max_tokens" in low:
                    with_max_tokens = False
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


_PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_.-]+\.(?:mjs|cjs|js|jsx|ts|tsx|json|yaml|yml|md|txt|css|html|svg|py|gd|cs|sh|bat|ps1))"
    r"(?![A-Za-z0-9_./\\-])"
)
_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,40}$")
_SCRIPT_NAME_STOPWORDS = {
    "package",
    "json",
    "scripts",
    "script",
    "node",
    "npm",
    "run",
    "mjs",
    "cjs",
    "js",
    "ts",
    "and",
    "or",
    "the",
    "of",
    "in",
    "on",
    "to",
    "not",
    "missing",
    "exists",
    "changed_files",
    "artifact_excerpts",
    "l1_report",
    "tools",
    "src",
    "build_check",
    "game",
    "true",
    "false",
    "null",
    "none",
}
_MISMATCH_KEYWORD_RE = re.compile(
    r"(?:不符|不一致|不匹配|矛盾|脱节|mismatch|inconsistent|contradict|wrong|incorrect|differs)",
    re.I,
)
# 文件缺失类指控必须匹配显式缺失措辞，且路径必须被该措辞明确指向。
# 区分“文件不存在 / 未包含在 changed_files 清单”与“字段值不在契约枚举内”等内容类表述。
_MISSING_PREDICATE_STRONG_RE = re.compile(
    r"(?:不存在|缺失|缺少|悬空|"
    r"missing|not\s+found|not\s+present|does\s+not\s+exist|no\s+such|absent|dangling)",
    re.I,
)
_MISSING_PREDICATE_CONTEXT_RE = re.compile(
    r"(?:未提供|未包含|未在|不在|没有|无此|未出现|未列入|未纳入|"
    r"not\s+in|not\s+listed|not\s+included|is\s+not\s+in|isn't\s+in)",
    re.I,
)
_FILE_LIST_CONTEXT_RE = re.compile(
    r"(?:changed_files|artifact_excerpts|文件清单|清单|文件列表|产出文件|产出|"
    r"excerpts|l1_report|工作区|workspace|仓库|repo|交付物)",
    re.I,
)
_CLAIM_CONNECTORS = r"(?:在|于|也|均|都|并|则|仍|既|且|还|不|出现|包含|列入|纳入|提供|被)"
_AFTER_MISSING_MID = (
    r"[\s`'\"“”‘’()\[\]{}<>，、,:：]*(?:(?:" + _CLAIM_CONNECTORS + r")\s*)*"
)
_SAFE_CLAIM_GAP_TOKEN = (
    r"(?:[\s`'\"“”‘’()\[\]{}<>，、,:：]|"
    r"文件|脚本|目标|路径|清单|文件清单|文件列表|产出文件|产出|交付物|"
    r"changed_files|artifact_excerpts|excerpts|l1_report|工作区|workspace|仓库|repo|"
    r"与|和|及|或|并|也|均|都|既|且|但|而|的|中|里|内|该|这些|上述|以下|等|本身|分别|以及|"
    r"包含|提供|出现|列入|纳入|在|于)"
)
_BEFORE_MISSING_CLAIM_RE = re.compile(
    r"(?:" + _MISSING_PREDICATE_STRONG_RE.pattern + r"|" + _MISSING_PREDICATE_CONTEXT_RE.pattern + r")"
    + _SAFE_CLAIM_GAP_TOKEN
    + r"*$",
    re.I,
)
_AFTER_MISSING_MODIFIER = (
    r"(?:[\s，、,:：;；。`'\"“”‘’()\[\]{}<>]|"
    r"该|这|此|上述|这些|文件|脚本|目标|路径|本身|也|均|都|并|则|仍|既|且|但|而|与|和|及|或|还|却|不)*"
)
_AFTER_MISSING_CLAIM_RE = re.compile(
    r"^"
    + _AFTER_MISSING_MODIFIER
    + r"(?:"
    + _MISSING_PREDICATE_STRONG_RE.pattern
    + r"|"
    + _MISSING_PREDICATE_CONTEXT_RE.pattern
    + _AFTER_MISSING_MID
    + _FILE_LIST_CONTEXT_RE.pattern
    + r")",
    re.I,
)
_FILE_LIST_ABSENCE_PHRASE_RE = re.compile(
    r"(?:"
    + _MISSING_PREDICATE_CONTEXT_RE.pattern
    + _AFTER_MISSING_MID
    + _FILE_LIST_CONTEXT_RE.pattern
    + r")",
    re.I,
)
_AFTER_PREDICATE_CONTENT_START_RE = re.compile(
    r"^(?:字段|属性|逻辑|校验|验证|枚举|值|函数|方法|实现|分支|处理|检查|测试|代码|注释|类型|接口|配置|约束|边界|异常|"
    r"validation|check|logic|field|value|enum|handling|branch|implementation)",
    re.I,
)
_ENUM_OR_LOGIC_CLAIM_RE = re.compile(
    r"(?:枚举|enum|值域|取值范围|合法值|非法值|允许值|白名单|whitelist|"
    r"未校验|未验证|未比对|未检查|只读取|仅读取|未读取|逻辑|边界|分支|"
    r"should\s+validate|not\s+validated|logic|allowed\s+values)",
    re.I,
)


def _norm_rel_path(value: Any) -> str:
    s = str(value or "").strip().strip("`'\"“”‘’()[]{}<>，。；：、,;:")
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _extract_paths(text: str) -> List[str]:
    paths: List[str] = []
    for match in _PATH_TOKEN_RE.finditer(str(text or "")):
        path = _norm_rel_path(match.group(1))
        if path and path not in paths:
            paths.append(path)
    return paths


def _path_in_known_files(candidate: str, known_paths: set[str]) -> bool:
    cand = _norm_rel_path(candidate)
    if not cand:
        return False
    if cand in known_paths:
        return True
    return any(known.endswith("/" + cand) for known in known_paths)


def _package_relative_candidates(pkg_path: str, token: str) -> List[str]:
    tok = _norm_rel_path(token)
    if not tok:
        return []
    candidates = [tok]
    pkg_dir = pkg_path.rsplit("/", 1)[0] if "/" in pkg_path else ""
    if pkg_dir:
        combined = _norm_rel_path(pkg_dir + "/" + tok)
        if combined not in candidates:
            candidates.insert(0, combined)
    return candidates


def _package_json_entries(excerpts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for item in excerpts or []:
        if not isinstance(item, dict) or item.get("kind") != "text":
            continue
        path = _norm_rel_path(item.get("path"))
        if path.rsplit("/", 1)[-1].lower() != "package.json":
            continue
        content = str(item.get("content") or "")
        scripts: Optional[Dict[str, str]] = None
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                raw_scripts = obj.get("scripts")
                if raw_scripts is None:
                    scripts = {}
                elif isinstance(raw_scripts, dict):
                    scripts = {str(k): str(v) for k, v in raw_scripts.items() if str(k).strip()}
        except Exception:
            scripts = None
        entries.append(
            {
                "path": path,
                "content": content,
                "scripts": scripts,
                "truncated": bool(item.get("truncated")),
            }
        )
    return entries


def _script_command_targets(command: str) -> List[str]:
    return _extract_paths(command)


def _script_references_target(scripts: Dict[str, str], pkg_path: str, target: str) -> bool:
    target_norm = _norm_rel_path(target)
    if not target_norm:
        return False
    target_base = target_norm.rsplit("/", 1)[-1]
    candidates = _package_relative_candidates(pkg_path, target_norm)
    for command in scripts.values():
        cmd_norm = str(command).replace("\\", "/")
        if any(cand and cand in cmd_norm for cand in candidates):
            return True
        if target_base and re.search(
            r"(?<![A-Za-z0-9_.-])" + re.escape(target_base) + r"(?![A-Za-z0-9_.-])", cmd_norm
        ):
            return True
    return False


def _build_deterministic_checks(
    excerpts: List[Dict[str, Any]], changed_files: List[str]
) -> List[Dict[str, Any]]:
    """确定性核验 package.json scripts 目标文件是否真实存在于文件清单/摘录中。"""
    known_paths = {_norm_rel_path(p) for p in changed_files if _norm_rel_path(p)}
    for item in excerpts or []:
        if isinstance(item, dict):
            path = _norm_rel_path(item.get("path"))
            if path:
                known_paths.add(path)
    checks: List[Dict[str, Any]] = []
    for pkg in _package_json_entries(excerpts):
        scripts = pkg.get("scripts")
        if not isinstance(scripts, dict):
            continue
        for name, command in sorted(scripts.items()):
            for target in _script_command_targets(command):
                candidates = _package_relative_candidates(pkg["path"], target)
                resolved = next((c for c in candidates if _path_in_known_files(c, known_paths)), candidates[0])
                checks.append(
                    {
                        "package_json": pkg["path"],
                        "script": name,
                        "target": target,
                        "resolved_path": resolved,
                        "target_exists": _path_in_known_files(target, known_paths)
                        or any(_path_in_known_files(c, known_paths) for c in candidates),
                    }
                )
    return checks


def _extract_claimed_script_names(clause: str) -> List[str]:
    names: List[str] = []

    def _add(token: str) -> None:
        tok = str(token or "").strip().strip("`'\"“”‘’()[]{}<>，。；：、,;:")
        if (
            _SCRIPT_NAME_RE.fullmatch(tok)
            and tok.lower() not in _SCRIPT_NAME_STOPWORDS
            and tok not in names
        ):
            names.append(tok)

    def _add_backticked(segment: str) -> None:
        for match in re.finditer(r"`([^`\n]{1,60})`", segment):
            token = match.group(1).strip()
            if "/" not in token and "\\" not in token and "." not in token:
                _add(token)

    # 只在 package.json/scripts 声明语境中提取反引号脚本名，避免把同一子句里
    # 无关的真实缺陷标识符误当成虚构脚本名。
    for match in re.finditer(r"(?:package\.json|scripts?|脚本)([^。；;\n]{0,200})", clause, re.I):
        segment = re.split(
            r"但|然而|不过|；|;|。|\bhowever\b|\bbut\b|\bwhile\b",
            match.group(1),
            maxsplit=1,
            flags=re.I,
        )[0]
        _add_backticked(segment)
    for match in re.finditer(r"(?:scripts?|脚本)\s*[:：]?\s*([^。；;\n]{0,160})", clause, re.I):
        segment = re.split(
            r"(?:分别)?指向|指向|referenc|point|对应|分别|，但|但|然而|不过|和|与|以及",
            match.group(1),
            maxsplit=1,
            flags=re.I,
        )[0]
        for token in re.split(r"[、,，/\s]+", segment):
            _add(token)
    for match in re.finditer(r"npm\s+run\s+([A-Za-z][A-Za-z0-9_-]*)", clause):
        _add(match.group(1))
    return names


def _extract_claimed_script_targets(clause: str) -> List[str]:
    targets: List[str] = []
    for match in re.finditer(
        r"(?:指向|referenc\w*|point\w*\s+to|targets?\s+to|对应)\s*([^。；;\n]{0,200})",
        clause,
        re.I,
    ):
        for path in _extract_paths(match.group(1)):
            if path not in targets:
                targets.append(path)
    return targets


def _has_positive_script_assertion(clause: str) -> bool:
    if not re.search(r"package\.json|\bscripts?\b|脚本", clause, re.I):
        return False
    if not re.search(
        r"(?<!未)(?<!不)(?<!没)(?:声明|包含|含有|定义|配置|写死|硬编码)|"
        r"(?<![a-z])(?:declare[sd]?|contain[s]?|include[s]?|define[sd]?)",
        clause,
        re.I,
    ):
        return False
    if re.search(
        r"(?:package\.json|scripts?|脚本)[^。\n]{0,40}?"
        r"(?:未声明|未包含|未定义|未配置|没有|缺少|缺失|不含|不包含|未出现|不存在|无此|"
        r"does\s+not|doesn't|missing|no\s+scripts)",
        clause,
        re.I,
    ) and not re.search(
        r"(?:声明了|包含了|含有|定义了|配置了|declares?|contains?|includes?|defines?)",
        clause,
        re.I,
    ):
        return False
    if re.search(r"(?:scripts?|脚本)\s*[:：]", clause, re.I):
        return True
    return bool(
        re.search(
            r"(?<!未)(?<!不)(?<!没)(?:声明|包含|含有|定义了|配置了|declare[sd]?|contain[s]?|include[s]?|define[sd]?)"
            r"[^。\n]{0,100}?(?:`|'|\"|[A-Za-z])",
            clause,
            re.I,
        )
    )


def _package_claim_candidates(
    clause: str, package_entries: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    explicit_paths = [
        p for p in _extract_paths(clause) if p.rsplit("/", 1)[-1].lower() == "package.json"
    ]
    candidates = list(package_entries)
    if explicit_paths:
        candidates = [
            pkg
            for pkg in candidates
            if any(
                pkg.get("path") == p
                or str(pkg.get("path") or "").endswith("/" + p)
                or p.endswith("/" + str(pkg.get("path") or ""))
                for p in explicit_paths
            )
        ]
    # 截断的摘录无法可靠证伪“脚本不存在”，宁可保留 FAIL。
    return [pkg for pkg in candidates if not pkg.get("truncated")]


def _package_entry_has_script_name(pkg: Dict[str, Any], name: str) -> bool:
    scripts = pkg.get("scripts")
    if isinstance(scripts, dict):
        return name in scripts
    content = str(pkg.get("content") or "")
    return bool(
        re.search(r"(?<![A-Za-z0-9_-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", content)
    )


def _package_entry_references_target(pkg: Dict[str, Any], target: str) -> bool:
    scripts = pkg.get("scripts")
    if isinstance(scripts, dict):
        return _script_references_target(scripts, str(pkg.get("path") or ""), target)
    content = str(pkg.get("content") or "")
    return target in content or target.rsplit("/", 1)[-1] in content


def _refute_package_script_claim(
    clause: str,
    package_entries: List[Dict[str, Any]],
    known_paths: set[str],
) -> Optional[str]:
    if not package_entries or not re.search(r"package\.json", clause, re.I):
        return None
    if not _has_positive_script_assertion(clause):
        return None
    candidates = _package_claim_candidates(clause, package_entries)
    if not candidates:
        return None
    claimed_names = _extract_claimed_script_names(clause)
    claimed_targets = _extract_claimed_script_targets(clause)
    # 仅当所有匹配到的 package.json 摘录都确实缺少该脚本/目标时才证伪，
    # 避免多 package.json 或截断摘录场景误删真实指控。
    fabricated_names = [
        name
        for name in claimed_names
        if all(not _package_entry_has_script_name(pkg, name) for pkg in candidates)
    ]
    fabricated_targets = [
        target
        for target in claimed_targets
        if all(not _package_entry_references_target(pkg, target) for pkg in candidates)
    ]
    reasons: List[str] = []
    if fabricated_names:
        scripts_union: List[str] = []
        has_scripts_dict = False
        for pkg in candidates:
            scripts = pkg.get("scripts")
            if isinstance(scripts, dict):
                has_scripts_dict = True
                for name in sorted(scripts):
                    if name not in scripts_union:
                        scripts_union.append(name)
        if has_scripts_dict:
            reasons.append(
                f"声称 package.json 声明脚本 {fabricated_names}，但实际摘录 scripts 仅为 {sorted(scripts_union)}"
            )
        else:
            reasons.append(
                f"声称 package.json 声明脚本 {fabricated_names}，但摘录内容中未出现这些脚本名"
            )
    if fabricated_targets:
        reasons.append(
            f"声称 scripts 指向 {fabricated_targets}，但实际摘录 scripts 未引用这些目标"
        )
    return "；".join(reasons) if reasons else None


def _match_after_missing_claim(after: str) -> Optional[re.Match]:
    match = _AFTER_MISSING_CLAIM_RE.match(str(after or ""))
    if not match:
        return None
    rest = str(after or "")[match.end() :].lstrip()
    if _AFTER_PREDICATE_CONTENT_START_RE.match(rest):
        # 例如 “state_reducer.js 缺失字段校验 / 不存在枚举校验” 是在描述文件内容，
        # 不是指控文件本身缺失。
        return None
    return match


def _after_path_supports_file_absence(after: str) -> bool:
    s = str(after or "").strip().lstrip("`'\"“”‘’()[]{}<>")
    if not s:
        return True
    if s.startswith(("中", "里", "内", "的", "所", "上", "下")):
        return False
    rest = re.sub(
        r"^[\s，、,:：;；。`'\"“”‘’()\[\]{}<>]*(?:也|均|都|并|则|仍|既|且|但|而|与|和|及|或|以及)*[\s，、,:：]*",
        "",
        s,
    )
    if not rest:
        return True
    if re.match(r"^(?:文件|脚本|目标|路径|等|清单|产出|交付物)", rest):
        return True
    return bool(_match_after_missing_claim(rest))


def _refute_missing_file_claim(
    clause: str,
    package_entries: List[Dict[str, Any]],
    known_paths: set[str],
) -> Optional[str]:
    if not (
        _MISSING_PREDICATE_STRONG_RE.search(clause)
        or _MISSING_PREDICATE_CONTEXT_RE.search(clause)
    ):
        return None
    accused: List[str] = []

    def _add_accused(path: str) -> None:
        path = _norm_rel_path(path)
        if path and path not in accused:
            accused.append(path)

    for match in _PATH_TOKEN_RE.finditer(clause):
        path = _norm_rel_path(match.group(1))
        sent_start = (
            max(
                clause.rfind("。", 0, match.start()),
                clause.rfind("；", 0, match.start()),
                clause.rfind(";", 0, match.start()),
                clause.rfind("\n", 0, match.start()),
            )
            + 1
        )
        before = clause[sent_start : match.start()]
        sent_end_positions = [
            pos
            for pos in (
                clause.find("。", match.end()),
                clause.find("；", match.end()),
                clause.find(";", match.end()),
                clause.find("\n", match.end()),
            )
            if pos != -1
        ]
        sent_end = min(sent_end_positions) if sent_end_positions else len(clause)
        after = clause[match.end() : sent_end]
        after_trim = after.strip().lstrip("`'\"“”‘’()[]{}<>")
        if after_trim.startswith(("中", "里", "内", "的", "所", "上", "下")):
            # 路径后紧跟“中/里/内/的…”是在描述该文件内容，不是指控文件缺失。
            continue
        if _match_after_missing_claim(after):
            _add_accused(path)
            continue
        if _BEFORE_MISSING_CLAIM_RE.search(before) and _after_path_supports_file_absence(after):
            _add_accused(path)
    # “既不在 changed_files 也不在 artifact_excerpts 中”常回指 package.json scripts 目标。
    if (
        package_entries
        and re.search(r"package\.json|scripts?|脚本", clause, re.I)
        and _FILE_LIST_ABSENCE_PHRASE_RE.search(clause)
        and re.search(r"(?:这些|这(?:几|四)?个|该|上述|所列|指向的?)(?:文件|脚本|目标)", clause)
    ):
        for target in _extract_claimed_script_targets(clause):
            _add_accused(target)

    if not accused:
        return None
    present: List[str] = []
    absent: List[str] = []
    for path in accused:
        candidates = [path]
        for pkg in package_entries:
            candidates.extend(_package_relative_candidates(pkg["path"], path))
        if any(_path_in_known_files(cand, known_paths) for cand in candidates):
            present.append(path)
        else:
            absent.append(path)
    if present and not absent:
        return f"指控文件缺失 {present}，但该路径实际存在于 changed_files/artifact_excerpts 文件清单中"
    return None


def _refute_content_mismatch_claim(
    clause: str,
    text_excerpts: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    if not _MISMATCH_KEYWORD_RE.search(clause):
        return None
    if _ENUM_OR_LOGIC_CLAIM_RE.search(clause):
        # 枚举/值域/逻辑类指控无法从摘录直接证伪，保留为 FAIL。
        return None
    path_matches = list(_PATH_TOKEN_RE.finditer(clause))
    matched_excerpts: List[Tuple[str, Dict[str, Any]]] = []
    for path_match in path_matches:
        path = _norm_rel_path(path_match.group(1))
        for excerpt_path, excerpt in text_excerpts.items():
            if (
                excerpt_path == path
                or excerpt_path.endswith("/" + path)
                or path.endswith("/" + excerpt_path)
            ) and (excerpt_path, excerpt) not in matched_excerpts:
                matched_excerpts.append((excerpt_path, excerpt))
    if not matched_excerpts:
        return None
    literal_patterns = (
        r"(?:包含|含有|写死|硬编码|定义了|配置了)\s*(?:了)?\s*(?:字面量|字符串|片段|值)?\s*"
        r"[`'\"“「]([^`'\"”」\n]{2,80})[`'\"”」]",
        r"(?:字段|属性|变量|常量|配置项|初始值|值|内容)[^，。；\n]{0,24}?(?:为|是|=|:)\s*"
        r"[`'\"“「]([^`'\"”」\n]{2,80})[`'\"”」]",
        r"(?:contains?|declares?|hardcodes?|defines?)\s+[`'\"“「]([^`'\"”」\n]{2,80})[`'\"”」]",
    )
    literals: List[Tuple[str, int]] = []
    for pattern in literal_patterns:
        for match in re.finditer(pattern, clause, re.I):
            literal = match.group(1).strip()
            if literal and all(literal != existing for existing, _ in literals):
                literals.append((literal, match.start(1)))
    if not literals:
        return None
    refuted_literals: List[str] = []
    for literal, pos in literals:
        if not re.fullmatch(r"[A-Za-z0-9_./:=\-\[\]{}()'\" ,]+", literal):
            # 非字面量/无法确定归属的内容，宁可保留 FAIL。
            return None
        preceding_paths = [pm for pm in path_matches if pm.end() <= pos]
        if preceding_paths:
            target_path = _norm_rel_path(preceding_paths[-1].group(1))
            targets = [
                excerpt
                for excerpt_path, excerpt in matched_excerpts
                if excerpt_path == target_path
                or excerpt_path.endswith("/" + target_path)
                or target_path.endswith("/" + excerpt_path)
            ]
        else:
            targets = [excerpt for _, excerpt in matched_excerpts]
        if not targets or any(excerpt.get("truncated") for excerpt in targets):
            return None
        if any(literal in str(excerpt.get("content") or "") for excerpt in targets):
            # 摘录确实包含该字面片段，不能证伪此指控（宁可保留 FAIL）。
            return None
        refuted_literals.append(literal)
    if not refuted_literals:
        return None
    return f"声称文件内容包含 {refuted_literals!r}，但提供的摘录中未出现该片段"


def _split_claim_clauses(evidence: str) -> List[str]:
    text = str(evidence or "").strip()
    if not text:
        return []
    markers = list(re.finditer(r"(?:^|(?<=[\s。；;]))(\d+[).、]\s*)", text, re.M))
    if len(markers) >= 2:
        clauses: List[str] = []
        for idx, marker in enumerate(markers):
            start = marker.start()
            end = markers[idx + 1].start() if idx + 1 < len(markers) else len(text)
            segment = text[start:end].strip()
            if segment:
                clauses.append(segment)
        return clauses
    parts = [part.strip() for part in re.split(r"(?<=[。；;!?！？])\s*|\n+", text) if part.strip()]
    return parts or [text]


def _apply_grounding_review(
    findings: List[VerifyFinding],
    *,
    excerpts: List[Dict[str, Any]],
    changed_files: List[str],
) -> Tuple[List[VerifyFinding], List[Dict[str, Any]], List[str]]:
    """程序化复核 L2 QA 确定性指控，剔除无根据的 FAIL 依据，保留有根据的 FAIL。"""
    known_paths = {_norm_rel_path(p) for p in changed_files if _norm_rel_path(p)}
    text_excerpts: Dict[str, Dict[str, Any]] = {}
    for item in excerpts or []:
        if not isinstance(item, dict):
            continue
        path = _norm_rel_path(item.get("path"))
        if path:
            known_paths.add(path)
        if path and item.get("kind") == "text":
            text_excerpts[path] = {
                "content": str(item.get("content") or ""),
                "truncated": bool(item.get("truncated")),
            }
    package_entries = _package_json_entries(excerpts)
    reviewed: List[VerifyFinding] = []
    discarded: List[Dict[str, Any]] = []
    notes: List[str] = []

    for finding in findings:
        if finding.result != "FAIL":
            reviewed.append(finding)
            continue
        clauses = _split_claim_clauses(finding.evidence)
        if not clauses:
            reviewed.append(finding)
            continue
        evaluated: List[List[Any]] = []
        refuted_package_any = False
        package_tokens: List[str] = []
        for clause in clauses:
            pkg_reason = _refute_package_script_claim(clause, package_entries, known_paths)
            reason = (
                pkg_reason
                or _refute_missing_file_claim(clause, package_entries, known_paths)
                or _refute_content_mismatch_claim(clause, text_excerpts)
            )
            if pkg_reason:
                refuted_package_any = True
                for token in _extract_claimed_script_names(clause) + _extract_claimed_script_targets(clause):
                    if token not in package_tokens:
                        package_tokens.append(token)
            evaluated.append([clause, reason])
        if refuted_package_any:
            for item in evaluated:
                if item[1]:
                    continue
                clause = item[0]
                if re.search(r"package\.json|\bscripts?\b|脚本|悬空|dangling", clause, re.I) or any(
                    token and token in clause for token in package_tokens
                ):
                    item[1] = "与已被证伪的 package.json scripts 指控存在依赖关系"
        kept: List[str] = []
        dropped: List[Tuple[str, str]] = []
        for clause, reason in evaluated:
            if reason:
                dropped.append((clause, str(reason)))
            else:
                kept.append(clause)
        if not dropped:
            reviewed.append(finding)
            continue
        reason_summary = "；".join(reason for _, reason in dropped)
        record = {
            "ac_id": finding.ac_id,
            "reason": reason_summary[:400],
            "clauses": [clause[:200] for clause, _ in dropped][:4],
        }
        discarded.append(record)
        if not kept:
            reviewed.append(
                VerifyFinding(
                    ac_id=finding.ac_id,
                    result="PASS",
                    defect_type=None,
                    evidence=(
                        "原 FAIL finding 经程序化复核判定为 ungrounded，已从 FAIL 依据中剔除："
                        + reason_summary[:600]
                    ),
                    requirement_quote=None,
                    fix_hint="",
                    suspect_upstream_task_id=None,
                )
            )
            notes.append(
                f"[grounding] 剔除整条 ungrounded finding（ac_id={finding.ac_id}）：{reason_summary[:300]}"
            )
        else:
            reviewed.append(finding.model_copy(update={"evidence": " ".join(kept).strip()}))
            notes.append(
                f"[grounding] 从 finding（ac_id={finding.ac_id}）中剔除 ungrounded 子句：{reason_summary[:300]}"
            )
    if discarded:
        notes.append("[grounding] discarded_findings=" + json.dumps(discarded, ensure_ascii=False))
    return reviewed, discarded, notes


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
    if not isinstance(acs, list):
        acs = []
    required_ac_ids: List[str] = []
    for ac in acs:
        if isinstance(ac, dict):
            ac_id = str(ac.get("ac_id") or "").strip()
        elif isinstance(ac, str):
            ac_id = ac.strip()
        else:
            ac_id = ""
        if ac_id and ac_id not in required_ac_ids:
            required_ac_ids.append(ac_id)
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
        "required_ac_ids": required_ac_ids,
        "ac_coverage_requirement": (
            "findings 必须为 required_ac_ids 中每一个 ac_id 输出恰好一条 finding（result 为 PASS 或 FAIL）；"
            "不得省略 PASS 条款，也不得只写进 notes。"
        ),
        "l1_report": l1_report.model_dump(mode="json"),
        "canon_entries": ctx.get("canon_entries", []),
        "adr_entries": ctx.get("adr_entries", []),
        "artifact_excerpts": excerpts,
        "deterministic_checks": _build_deterministic_checks(excerpts, changed_files),
    }
    art_aud_guidance = ""
    if task.kind in (TaskKind.ART, TaskKind.AUD):
        art_aud_guidance = (
            "对于 ART/AUD 自动化管线任务，二进制 SVG/WAV 由确定性资产合成器根据 index.yaml 的 items 自动落盘为几何矢量代理/可循环 PCM 切片；"
            "你应严格核查：1) index.yaml 是否完整覆盖全部 AC、状态/事件绑定与全局约束（无自相矛盾）；"
             "2) items 中引用的每个资产文件是否均已真实落盘且尺寸/色板/时长/无削波均与 L1 报告一致；"
             "对『可无缝循环 30 秒 / 总时长 60-90 秒』类 AC：loop=true + 循环元数据/intent 说明，"
             "或 duration_sec 达合成器上限（30s，如 duration_sec=30.0）即视为满足；"
             "不得要求单文件 >30s，不得因 duration_sec=30.0 判 FAIL；"
             "占位素材阶段：允许 ART 使用合成器生成的极简占位 SVG（单 rect/circle 几何体），允许 AUD 使用合成代理 WAV；"
             "不得因『SVG 仅为极简占位几何体/缺复杂视觉要素』或『音频为代理波形』判 FAIL，"
             "只核查结构（items 数量与 kind、file/size_px/base_frame_id/binds 字段合法、binds 仅 state_id+value、契约内 ID 精确、未越界写域、未手写 PNG/WAV 字节）；"
             "不要仅因自动化合成资产并非人工精绘位图或数分钟录音室母带而判 FAIL。"
        )
    sys_prompt = (
        "你是独立 QA 验收专家，必须严守作者与评者分离。"
        "必须仔细审查 artifact_excerpts 中的真实产出代码/文本/资源，检查是否存在针对测试场景写死作弊、遗漏边界分支或风格违背。"
        + "artifact_excerpts 中 truncated=true 仅表示展示片段截断，不代表产物文件不完整，不得据此判缺件。"
        + art_aud_guidance
        + "覆盖强制要求：对 acceptance_criteria（user payload 的 required_ac_ids）中的每一个 ac_id，"
        "必须在 findings 数组里输出恰好一条 finding（result 为 PASS 或 FAIL）；"
        "不允许省略通过的条款，也不允许只写进 notes。缺任何 ac_id 视为审阅结构不完整。"
        "PASS finding 最小示例："
        '{"ac_id":"<ac_id>","result":"PASS","defect_type":"NONE","evidence":"<简述依据>",'
        '"requirement_quote":"<AC 原文>","fix_hint":null,"suspect_upstream_task_id":null}。'
        "notes 只放额外说明，不能替代 findings。"
        + "若当前为 INTEG / QA_FINAL 联调任务且缺陷根因在上游已合并任务（必须在 depends_on 内），请在 finding 中填写 suspect_upstream_task_id。"
        "若判 REQUIREMENT_DEFECT，必须逐字引用需求原文填入 requirement_quote。"
        "契约边界（硬约束）：不得要求契约外 ID，即不得要求 producer 新增 contracts/state_events.json、"
        "contracts/asset_schemas.json 等冻结契约中不存在的 IN_*/ST_*/EVT_* 标识符（新增会触发 L1 CONTRACT.ID.CLOSED 失败）。"
        "契约内已有输入/事件可通过场景 action 的可选 mode（如 mode: 'unbind'/'bind'）与规则的 mode、"
        "when_state（字面量或 {eq,ne,lt,lte,gt,gte,in} 操作符对象）、set_state（字面量或 '+N'/'-N'）区分语义；"
        "能按可表达方式实现/核对的，不得因缺新 ID 判 FAIL。"
        "REQUIREMENT_DEFECT 仅用于契约不可表达（冻结契约内确实无法实现）的 AC，而不是 IMPLEMENTATION FAIL；"
        "此类诉求只能写入 notes 或作为 REQUIREMENT_DEFECT 的 finding，不得据此判 IMPLEMENTATION FAIL。"
        "只在冻结契约（allowed_contract_ids 的 IN_*/ST_*/EVT_* 与现有 schema 字段、场景 action 可选 mode/context）"
        "可表达的范围内做 IMPLEMENTATION 判定；"
        "若某 AC 要求的行为在冻结契约内无法表达（例如需要新增输入载荷字段/按碎片或锚点类型区分但契约无此字段、"
        "需要新增 ID），不得据此判 IMPLEMENTATION FAIL；应写入 notes，或按设计标 REQUIREMENT_DEFECT finding"
        "（仅当该 AC 在契约内确实无法满足时）。"
        "仍对契约内可表达但未实现/实现错误的行为判 FAIL（如缺前置校验、重复触发、绕过 de-dup、状态写入错、越界写域等）。"
        "决策一致性（硬约束）：若所有 findings 都是 PASS，decision 必须为 PASS；"
        "只要有一条 FAIL，decision 必须为 FAIL；decision 必须与 findings 一致。"
        "强制证据接地规则：任何关于文件缺失、脚本悬空、字段内容不符的 FAIL 指控，"
        "必须逐字引用 artifact_excerpts 或文件清单中的对应片段作为证据；"
        "无法在提供的摘录中直接看到的，只能写入 notes，不得作为 FAIL 依据。"
        "只依据提供的摘录与确定性检查结果审阅，不得臆测未提供的文件内容；"
        "deterministic_checks 给出 package.json scripts 目标文件存在性的确定性核验结果，可直接采信。"
        "严格返回 JSON: {decision: 'PASS'|'FAIL', findings: [{ac_id: str, result: 'PASS'|'FAIL', "
        "defect_type: 'IMPLEMENTATION'|'REQUIREMENT_DEFECT'|null, evidence: str, "
        "requirement_quote: str|null, fix_hint: str, suspect_upstream_task_id: str|null}], notes: '...'}。"
        "注意：defect_type 只能为 'IMPLEMENTATION'、'REQUIREMENT_DEFECT' 或 null（PASS 时填 null 或 'NONE'，均按 null 处理），严禁自造其他枚举值。"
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
    # 以 QA 实际收到的摘录/文件清单（workdir 快照）程序化复核确定性指控，
    # 仅剔除与摘录事实相矛盾的 ungrounded FAIL 依据，真实缺陷继续 FAIL。
    norm_findings, grounding_discarded, grounding_notes = _apply_grounding_review(
        norm_findings,
        excerpts=api_excerpts,
        changed_files=effective_files,
    )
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
                fix_hint=f"请逐条审阅全部 acceptance_criteria 并输出对应 finding（缺失：{missing_acs}）。",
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
    remaining_fail = any(f.result == "FAIL" for f in norm_findings)
    # 决策必须与 findings 一致：结构校验/缺失 AC 或任一 finding FAIL => FAIL；
    # 否则（findings 全 PASS 且无结构问题）一律判 PASS，即使模型误写 FAIL。
    decision = "FAIL" if (schema_problems or remaining_fail) else "PASS"
    grounding_override = bool(
        decision_values == "FAIL" and decision == "PASS" and grounding_discarded
    )
    notes_decision = ""
    if decision_values == "FAIL" and decision == "PASS" and not grounding_override:
        notes_decision = "[decision] 模型 decision=FAIL 与 findings 全 PASS 不一致，已规范化为 PASS。"
    elif decision_values == "PASS" and decision == "FAIL" and remaining_fail and not schema_problems:
        notes_decision = "[decision] 模型 decision=PASS 与 findings 含 FAIL 不一致，已规范化为 FAIL。"
    notes = (str(parsed.get("notes", "") if isinstance(parsed, dict) else "") + " " + extra).strip()
    if notes_decision:
        notes = (notes + " " + notes_decision).strip()
    if grounding_notes:
        notes = (notes + " " + " ".join(grounding_notes)).strip()
    if grounding_override:
        notes = (notes + " [grounding] 原 decision=FAIL 仅基于 ungrounded findings，程序化复核后改判 PASS。").strip()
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

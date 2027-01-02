"""独立表现层打磨闭环（VISUAL-POLISH，Item 46 Phase 3A）。

在逻辑门（entry contract / build / unit test / scenario replay / playability）
全绿之后，允许高审美模型只修改**受限表现层写域**，每轮强制重跑零逻辑回归
验证；任何写域越界、逻辑/回放/入口回归或验证异常都会立即丢弃候选并原子
恢复工作区到 ``logic_green_baseline``，确保最坏情况也不会把能玩的游戏修崩。

收敛护栏复用 ``se_contracts.visual_review.evaluate_visual_review_gate`` 的
5 道防死循环硬护栏；所有轮次、回滚原因与前后关键帧路径写入审计结果。
"""

from __future__ import annotations

import copy
import inspect
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from se_contracts import limits as _limits
from se_contracts.visual_contract import compact_visual_style_contract
from se_contracts.visual_review import (
    VISUAL_REVIEW_SCHEMA_VERSION,
    VisualGateDecision,
    evaluate_visual_review_gate,
)

VISUAL_POLISH_SCHEMA_VERSION = "visual_polish/v1"
VISUAL_POLISH_GATE_ENV = "SE_VISUAL_POLISH_V1"

_ENGINE_WEB = "web"
_ENGINE_GODOT = "godot"
_WEB_VISUAL_ENGINES = frozenset({"html5-web", "web-canvas-ts", "web", "html5", "canvas"})
_GODOT_ENGINES = frozenset({"godot4-2d", "godot", "godot4"})

_WEB_MODULE_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"})
_GODOT_VISUAL_SUFFIXES = frozenset({".gdshader", ".tres"})
_GODOT_HOOK_TOKENS = (
    "se_state",
    "se_drive",
    "se_get_state",
    "RuleRuntime",
    "rule_runtime",
    "systems/",
)
_SKIP_SNAPSHOT_DIRS = (".git", "__pycache__", ".godot", "node_modules")
_SNAPSHOT_IGNORE = shutil.ignore_patterns(*_SKIP_SNAPSHOT_DIRS)

_FORBIDDEN_WEB_CORE_MODULE_STEMS = frozenset({
    "runtime_core",
    "game_state",
    "contract_registry",
})


def visual_polish_v1_enabled() -> bool:
    """Feature switch ``SE_VISUAL_POLISH_V1`` (default ON; ``0/false/off/no`` disables)."""
    raw = os.environ.get(VISUAL_POLISH_GATE_ENV)
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "off", "no", "")


def _normalize_engine_family(engine: Optional[str]) -> str:
    text = str(engine or "").strip().lower()
    if text in _GODOT_ENGINES or "godot" in text:
        return _ENGINE_GODOT
    if text in _WEB_VISUAL_ENGINES or "web" in text or "html" in text or "canvas" in text:
        return _ENGINE_WEB
    return text


def _normalize_rel_path(raw: Any) -> Tuple[str, str]:
    """Normalize a candidate path; return (path, error_code). Never trusts raw input."""
    if not isinstance(raw, (str, Path)):
        return "", "invalid_path_type"
    text = str(raw).replace("\\", "/").strip()
    if not text:
        return "", "empty_path"
    max_len = int(_limits.VISUAL_POLISH_MAX_PATH_CHARS)
    if len(text) > max_len:
        return text[:max_len], "path_too_long"
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return text, "absolute_path"
    parts: List[str] = []
    for piece in text.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            return text, "path_traversal"
        parts.append(piece)
    if not parts:
        return "", "empty_path"
    return "/".join(parts), ""


def _check_forbidden_path(path: str) -> Tuple[str, str]:
    """Return (code, message) when path is in the absolute visual-polish deny list."""
    if path.startswith("contracts/"):
        return "forbidden_contracts", "禁止修改 contracts/* 契约文件"
    if path.startswith("game/src/systems/"):
        return "forbidden_systems", "禁止修改 game/src/systems/* 系统逻辑"
    if path.startswith("game/src/platform/"):
        return "forbidden_platform", "禁止修改 game/src/platform/* 平台运行时"
    if path.startswith("game/tests/"):
        return "forbidden_tests", "禁止修改 game/tests/* 测试文件"
    if path.startswith("game/tools/"):
        return "forbidden_tools", "禁止修改 game/tools/* 工具脚本"
    if path == "game/styles/theme_tokens.css":
        return "forbidden_theme_tokens", "禁止修改平台受管 game/styles/theme_tokens.css"
    if path.startswith("game/src/modules/"):
        rel = path[len("game/src/modules/"):]
        if "/" not in rel:
            stem = rel.split(".", 1)[0].lower()
            if stem in _FORBIDDEN_WEB_CORE_MODULE_STEMS:
                return "forbidden_core_module", f"禁止修改核心逻辑模块 game/src/modules/{rel}"
    if path.startswith(".git/") or path == ".git":
        return "forbidden_git", "禁止修改 .git/*"
    return "", ""


def _is_web_visual_path(path: str) -> bool:
    if path in ("game/styles.css", "game/index.html"):
        return True
    if path.startswith("game/assets/art/") and len(path) > len("game/assets/art/"):
        return True
    if path.startswith("game/src/modules/"):
        rel = path[len("game/src/modules/"):]
        if "/" in rel or not rel:
            return False
        suffix = Path(rel).suffix.lower()
        if suffix not in _WEB_MODULE_SUFFIXES:
            return False
        stem = Path(rel).stem.lower()
        if stem == "renderer" or "render" in stem or "view" in stem or "vfx" in stem:
            return True
    return False


def _is_godot_visual_path(path: str) -> bool:
    if path.startswith("game/assets/art/") and len(path) > len("game/assets/art/"):
        return True
    if path.startswith("game/resources/") and Path(path).name.lower().startswith("theme"):
        return True
    if not path.startswith("game/"):
        return False
    suffix = Path(path).suffix.lower()
    if suffix in _GODOT_VISUAL_SUFFIXES:
        return True
    if suffix == ".tscn":
        return "/" in path
    if suffix == ".gd":
        return "/" in path
    return False


def _target_to_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _normalize_file_map(value: Any) -> Dict[str, Any]:
    """Normalize a mapping/sequence of paths into a path->content map."""
    if value is None:
        return {}
    if isinstance(value, Mapping):
        out: Dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            norm, err = _normalize_rel_path(raw_key)
            if not err and norm:
                out[norm] = raw_val
        return out
    if isinstance(value, (str, Path)):
        norm, err = _normalize_rel_path(value)
        return {norm: None} if not err and norm else {}
    out = {}
    try:
        for item in value:
            norm, err = _normalize_rel_path(item)
            if not err and norm:
                out[norm] = None
    except TypeError:
        return {}
    return out


def _iter_changed_paths(changed_paths: Any) -> List[str]:
    if changed_paths is None:
        return []
    if isinstance(changed_paths, (str, Path)):
        return [str(changed_paths)]
    if isinstance(changed_paths, Mapping):
        return [str(k) for k in changed_paths.keys()]
    try:
        return [str(item) for item in changed_paths]
    except TypeError:
        return []


def _extract_web_index_hooks(content: str) -> Dict[str, Any]:
    hooks: Dict[str, Any] = {
        "game_start_testid": bool(re.search(r"""data-testid\s*=\s*["']game-start["']""", content, re.I)),
        "game_state_testid": bool(re.search(r"""data-testid\s*=\s*["']game-state["']""", content, re.I)),
        "data_game_state": bool(re.search(r"\bdata-game-state\b", content)),
        "has_data_input_id_attr": bool(re.search(r"\bdata-input-id\b", content)),
        "data_input_ids": set(re.findall(r"""data-input-id\s*=\s*["']([^"']+)["']""", content, re.I)),
        "has_module_script": False,
        "module_script_srcs": set(),
    }
    for tag in re.findall(r"<script\b[^>]*>", content, re.I | re.S):
        if re.search(r"""type\s*=\s*["']module["']""", tag, re.I):
            hooks["has_module_script"] = True
            src_match = re.search(r"""src\s*=\s*["']([^"']+)["']""", tag, re.I)
            if src_match:
                hooks["module_script_srcs"].add(src_match.group(1))
    return hooks


def _check_web_index_hooks(base_content: str, new_content: str) -> List[str]:
    base = _extract_web_index_hooks(base_content)
    new = _extract_web_index_hooks(new_content)
    errors: List[str] = []
    if base["game_start_testid"] and not new["game_start_testid"]:
        errors.append("禁止删除或破坏原有 data-testid=\"game-start\" 契约钩子")
    if base["game_state_testid"] and not new["game_state_testid"]:
        errors.append("禁止删除或破坏原有 data-testid=\"game-state\" 契约钩子")
    if base["data_game_state"] and not new["data_game_state"]:
        errors.append("禁止删除或破坏原有 data-game-state 契约钩子")
    if base["has_data_input_id_attr"]:
        if not new["has_data_input_id_attr"]:
            errors.append("禁止删除或破坏原有 data-input-id 契约钩子")
        missing_ids = sorted(base["data_input_ids"] - new["data_input_ids"])
        if missing_ids:
            errors.append("禁止删除或改写原有 data-input-id 值: " + ",".join(missing_ids))
    if base["has_module_script"]:
        if not new["has_module_script"]:
            errors.append("禁止删除原有 <script type=\"module\"> 入口脚本")
        missing_srcs = sorted(base["module_script_srcs"] - new["module_script_srcs"])
        if missing_srcs:
            errors.append("禁止删除或改写原有 module 入口 src: " + ",".join(missing_srcs))
    return errors


def _extract_godot_hooks(content: str) -> Dict[str, Any]:
    decl_lines = set()
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^(?:@export\s+)?var\s+se_state\b", stripped):
            decl_lines.add(stripped)
        elif re.match(r"^func\s+(?:se_drive|se_get_state)\s*\(", stripped):
            decl_lines.add(stripped)
    tokens = {tok for tok in _GODOT_HOOK_TOKENS if tok in content}
    script_lines = set(re.findall(r"""^\s*script\s*=\s*ExtResource\([^\n]+$""", content, re.M))
    ext_resource_gd = set(
        re.findall(r"""\[ext_resource[^\]]*path\s*=\s*["']([^"']+\.gd)["'][^\]]*\]""", content)
    )
    return {
        "decl_lines": decl_lines,
        "tokens": tokens,
        "script_lines": script_lines,
        "ext_resource_gd": ext_resource_gd,
    }


def _check_godot_hooks(path: str, base_content: str, new_content: str) -> List[str]:
    base = _extract_godot_hooks(base_content)
    new = _extract_godot_hooks(new_content)
    new_lines = {line.strip() for line in new_content.splitlines() if line.strip()}
    errors: List[str] = []
    for line in sorted(base["decl_lines"]):
        if line not in new_lines:
            errors.append(f"禁止删除或篡改 Godot 真实入口契约行: {line[:120]}")
    missing_tokens = sorted(base["tokens"] - new["tokens"])
    if missing_tokens:
        errors.append("禁止删除 se_state/se_drive/规则调用链符号: " + ",".join(missing_tokens))
    if path.endswith(".tscn"):
        missing_scripts = sorted(base["script_lines"] - new["script_lines"])
        if missing_scripts:
            errors.append("禁止删除或改写场景脚本绑定: " + "; ".join(s[:120] for s in missing_scripts))
        missing_ext = sorted(base["ext_resource_gd"] - new["ext_resource_gd"])
        if missing_ext:
            errors.append("禁止删除场景 .gd 资源声明: " + ",".join(missing_ext))
    return errors


def validate_visual_polish_write_scope(
    engine: Any,
    changed_paths: Any,
    base_files: Any = None,
    new_files: Any = None,
) -> Dict[str, Any]:
    """Static hard-reject validator for visual-polish write scope & hook protection.

    Returns a structured dict: ``ok`` / ``errors`` / ``violations`` / ``allowed_paths``.
    No caller can bypass scope checks silently: any absolute/traversal path, deny-listed
    file, non-visual module, deletion, or removed entry-contract hook produces ``ok=False``.
    """
    family = _normalize_engine_family(engine)
    base_map = _normalize_file_map(base_files)
    new_map = _normalize_file_map(new_files)
    has_new_map = bool(new_map)
    violations: List[Dict[str, str]] = []
    normalized_changed: List[str] = []
    allowed_paths: List[str] = []

    if family not in (_ENGINE_WEB, _ENGINE_GODOT):
        violations.append({
            "path": "",
            "code": "unsupported_engine",
            "message": f"不支持的视觉打磨引擎: {engine!r}",
        })

    changed_raw = _iter_changed_paths(changed_paths)
    max_changed = int(_limits.VISUAL_POLISH_MAX_CHANGED_PATHS)
    if len(changed_raw) > max_changed:
        violations.append({
            "path": "",
            "code": "too_many_changed_paths",
            "message": f"单轮变更路径数 {len(changed_raw)} 超过上限 {max_changed}",
        })

    for raw in changed_raw:
        path, err = _normalize_rel_path(raw)
        if err:
            violations.append({
                "path": path or str(raw),
                "code": err,
                "message": "路径非法（仅允许仓库内相对表现层路径）",
            })
            continue
        if path in normalized_changed:
            continue
        normalized_changed.append(path)
        forbid_code, forbid_msg = _check_forbidden_path(path)
        if forbid_code:
            violations.append({"path": path, "code": forbid_code, "message": forbid_msg})
            continue
        if family == _ENGINE_WEB and not _is_web_visual_path(path):
            violations.append({
                "path": path,
                "code": "outside_visual_write_scope",
                "message": "Web 表现层写域仅允许 game/styles.css、game/index.html、game/assets/art/* 与视觉渲染模块",
            })
            continue
        if family == _ENGINE_GODOT and not _is_godot_visual_path(path):
            violations.append({
                "path": path,
                "code": "outside_visual_write_scope",
                "message": "Godot 表现层写域仅允许 game/assets/art/*、game/resources/theme*、.gdshader/.tres/.tscn 与视觉脚本",
            })
            continue

        if has_new_map and path not in new_map:
            violations.append({
                "path": path,
                "code": "deleted_file",
                "message": "表现层打磨禁止删除文件（非破坏性视觉替换）",
            })
            continue

        if path == "game/index.html":
            base_val = _target_to_text(base_map.get(path)) if base_map else None
            new_val = _target_to_text(new_map.get(path)) if new_map else None
            if base_val is None or new_val is None:
                violations.append({
                    "path": path,
                    "code": "hook_protection_unverifiable",
                    "message": "缺少 base/new 内容，无法验证 index.html 契约钩子保护",
                })
                continue
            for msg in _check_web_index_hooks(base_val, new_val):
                violations.append({
                    "path": path,
                    "code": "index_contract_hook_violation",
                    "message": msg,
                })
        elif family == _ENGINE_GODOT and path.endswith((".gd", ".tscn")):
            base_val = _target_to_text(base_map.get(path)) if base_map else None
            new_val = _target_to_text(new_map.get(path)) if new_map else None
            if base_val is None:
                # New visual script / scene file: scope already checked; hook protection N/A.
                pass
            elif new_val is None:
                violations.append({
                    "path": path,
                    "code": "hook_protection_unverifiable",
                    "message": "缺少新内容，无法验证 Godot 入口/规则钩子保护",
                })
                continue
            else:
                for msg in _check_godot_hooks(path, base_val, new_val):
                    violations.append({
                        "path": path,
                        "code": "godot_contract_hook_violation",
                        "message": msg,
                    })

        if not any(v.get("path") == path for v in violations):
            allowed_paths.append(path)

    errors = [f"{v['path']}: {v['message']}" if v.get("path") else v["message"] for v in violations]
    return {
        "ok": not violations,
        "engine": str(engine or ""),
        "engine_family": family,
        "changed_paths": normalized_changed,
        "allowed_paths": allowed_paths,
        "violations": violations,
        "errors": errors,
    }


def _read_workspace_text(workspace: Path, rel_path: str) -> Optional[str]:
    try:
        target = (workspace / rel_path).resolve()
        root = workspace.resolve()
        if not str(target).lower().startswith(str(root).lower()):
            return None
        if not target.is_file():
            return None
        max_bytes = int(_limits.VISUAL_POLISH_MAX_FILE_BYTES)
        raw = target.read_bytes()
        if len(raw) > max_bytes:
            raw = raw[:max_bytes]
        if b"\x00" in raw:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def collect_visual_polish_source_files(workspace: Any, engine: Any = None) -> Dict[str, str]:
    """Read bounded allowed visual source files for prompts/producer context."""
    family = _normalize_engine_family(engine)
    root = Path(workspace)
    if not root.is_dir():
        return {}
    out: Dict[str, str] = {}
    max_files = int(_limits.VISUAL_POLISH_SOURCE_SCAN_MAX_FILES)
    for path in sorted(root.rglob("*")):
        if len(out) >= max_files:
            break
        if not path.is_file():
            continue
        if any(part in _SKIP_SNAPSHOT_DIRS for part in path.parts):
            continue
        rel = path.relative_to(root).as_posix()
        if _check_forbidden_path(rel)[0]:
            continue
        if family == _ENGINE_WEB and not _is_web_visual_path(rel):
            continue
        if family == _ENGINE_GODOT and not _is_godot_visual_path(rel):
            continue
        text = _read_workspace_text(root, rel)
        if text is not None:
            out[rel] = text
    return out


def build_visual_polish_prompt(
    engine: Any,
    visual_style_contract: Optional[Dict[str, Any]],
    visual_report: Optional[Dict[str, Any]],
    source_files: Optional[Mapping[str, str]],
    *,
    round_index: int = 1,
    max_chars: Optional[int] = None,
) -> str:
    """Build the bounded, contract-anchored visual-polish prompt (no logic/test edits)."""
    family = _normalize_engine_family(engine)
    max_total = int(max_chars or _limits.VISUAL_POLISH_PROMPT_MAX_CHARS)
    max_file_chars = int(_limits.VISUAL_POLISH_MAX_FILE_BYTES)
    report = visual_report if isinstance(visual_report, dict) else {}
    contract_compact = compact_visual_style_contract(visual_style_contract or {})
    failed_checks = report.get("failed_checks") or []
    guidance = report.get("visual_rework_guidance") or []
    vlm = report.get("visual_vlm_review") if isinstance(report.get("visual_vlm_review"), dict) else {}
    gate = report.get("visual_gate_decision") if isinstance(report.get("visual_gate_decision"), dict) else {}
    report_summary = {
        "passed": report.get("passed"),
        "failed_checks": list(failed_checks) if isinstance(failed_checks, list) else [],
        "visual_vlm_status": vlm.get("visual_vlm_status") or report.get("visual_vlm_status"),
        "visual_gate": {
            "action": gate.get("action"),
            "reason": gate.get("reason"),
            "p0_count": gate.get("p0_count"),
            "p1_count": gate.get("p1_count"),
            "mean_score": gate.get("mean_score"),
        },
        "rework_guidance": guidance if isinstance(guidance, list) else [],
        "vlm_defects": vlm.get("defects") if isinstance(vlm.get("defects"), list) else [],
        "vlm_summary": vlm.get("summary") or "",
    }
    report_json = json.dumps(report_summary, ensure_ascii=False)
    report_json = _limits.clip_head_tail(
        report_json, int(_limits.VISUAL_POLISH_DIFF_PREVIEW_CHARS) * 2
    )
    lines = [
        f"你是独立表现层视觉打磨工程师（VISUAL-POLISH，第 {int(round_index)} 轮，引擎族 {family}）。",
        "【硬约束】只允许修改表现层视觉文件；禁止修改任何逻辑、系统规则、状态机、测试、工具或契约文件（严禁修改任何逻辑、测试用例或用例脚本）。",
        (
            "Web 允许写域：game/styles.css、game/index.html、game/assets/art/*、"
            "game/src/modules/ 下匹配 renderer.* / *render* / *view* / *vfx* 的视觉模块。"
        ),
        (
            "Godot 允许写域：game/assets/art/*、game/resources/theme*、*.gdshader、*.tres、"
            "game/scenes/*.tscn 与视觉 .gd 脚本。"
        ),
        (
            "绝对禁写：contracts/*、game/src/systems/*、game/src/modules/runtime_core.*、"
            "game/src/modules/game_state.*、game/src/modules/contract_registry.*、"
            "game/src/platform/*、game/styles/theme_tokens.css、game/tests/*、game/tools/*。"
        ),
        (
            "入口契约保护：index.html 禁止删除或破坏原有 data-testid=\"game-start\" / "
            "data-testid=\"game-state\" / data-game-state / data-input-id / "
            "<script type=\"module\" src=\"...\">；Godot 禁止删除或篡改 se_state / se_drive / "
            "se_get_state 及规则调用链。"
        ),
        "【冻结视觉风格契约 visual_style_contract/v1】",
        json.dumps(contract_compact, ensure_ascii=False),
        "【当前视觉诊断摘要（L1 确定性检查 + VLM 看图评审）】",
        report_json,
        "【允许修改的表现层源码全文（只读参考，按需改动）】",
    ]
    files = source_files or {}
    for path in sorted(files):
        content = _limits.clip_head_tail(str(files[path]), max_file_chars)
        lines.append(f"=== FILE: {path} ===")
        lines.append(content)
    prompt = "\n".join(lines)
    return _limits.clip_head_tail(prompt, max_total)


def _safe_json(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _safe_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_safe_json(v) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return _safe_json(dump(mode="json"))
        except TypeError:
            try:
                return _safe_json(dump())
            except Exception:
                return str(value)
        except Exception:
            return str(value)
    return str(value)


def _call_producer(fn: Callable[..., Any], payload: Dict[str, Any]) -> Any:
    if not callable(fn):
        raise TypeError("polish_producer 必须为可调用对象")
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(payload)
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return fn(**payload)
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    kwargs = {
        p.name: payload[p.name]
        for p in params
        if p.name in payload
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    required = [
        p for p in params
        if p.default is inspect.Parameter.empty
        and p.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ]
    if len(positional) == 1 and positional[0].name not in payload:
        return fn(payload)
    if all(p.name in kwargs for p in required) and kwargs:
        return fn(**kwargs)
    if len(positional) == 1:
        return fn(payload)
    return fn(**kwargs) if kwargs else fn(payload)


def _call_verifier(fn: Callable[..., Any], workspace: Path, payload: Dict[str, Any]) -> Any:
    if not callable(fn):
        raise TypeError("verify_logic_and_visual 必须为可调用对象")
    merged = {"workspace": workspace, **payload}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(workspace, payload)
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return fn(**merged)
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    kwargs = {
        p.name: merged[p.name]
        for p in params
        if p.name in merged
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    required = [
        p for p in params
        if p.default is inspect.Parameter.empty
        and p.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ]
    if len(positional) == 1 and positional[0].name not in merged:
        return fn(workspace)
    if all(p.name in kwargs for p in required) and kwargs:
        return fn(**kwargs)
    if len(positional) == 1:
        return fn(workspace)
    return fn(**kwargs) if kwargs else fn()


def _snapshot_workspace(workspace: Path, backup_dir: Path) -> None:
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
    shutil.copytree(workspace, backup_dir, ignore=_SNAPSHOT_IGNORE, dirs_exist_ok=True)


def _restore_workspace(workspace: Path, backup_dir: Path) -> None:
    """Atomically restore every managed file of workspace to the baseline backup."""
    if not backup_dir.is_dir():
        return
    if workspace.exists():
        for child in list(workspace.iterdir()):
            if child.name in _SKIP_SNAPSHOT_DIRS:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    else:
        workspace.mkdir(parents=True, exist_ok=True)
    shutil.copytree(backup_dir, workspace, dirs_exist_ok=True, ignore=_SNAPSHOT_IGNORE)


def _extract_baseline(
    logic_green_baseline: Any, workspace: Optional[Path]
) -> Tuple[Optional[Path], Dict[str, Any]]:
    snapshot_dir: Optional[Path] = None
    meta: Dict[str, Any] = {}
    if isinstance(logic_green_baseline, (str, Path)):
        text = str(logic_green_baseline)
        candidate = Path(text).expanduser()
        if candidate.is_dir():
            snapshot_dir = candidate
            meta["snapshot_dir"] = str(candidate)
        elif text:
            meta["head_commit"] = text
    elif isinstance(logic_green_baseline, Mapping):
        for key in ("snapshot_dir", "baseline_dir", "workspace", "workdir", "path"):
            raw = logic_green_baseline.get(key)
            if raw:
                cand = Path(str(raw)).expanduser()
                if cand.is_dir():
                    snapshot_dir = cand
                    meta["snapshot_dir"] = str(cand)
                    break
        for key in ("head_commit", "commit", "head_tree", "tree", "baseline_id", "label", "source"):
            value = logic_green_baseline.get(key)
            if isinstance(value, (str, int, float)) and str(value):
                meta[key] = str(value)
        if workspace is not None and snapshot_dir is not None:
            meta["snapshot_dir"] = str(snapshot_dir)
    return snapshot_dir, meta


def _frames_summary(report: Any) -> List[Dict[str, Any]]:
    if not isinstance(report, dict):
        return []
    frames = report.get("frames")
    if not isinstance(frames, list) and report.get("capture_bundle_path"):
        try:
            bundle_path = Path(str(report["capture_bundle_path"]))
            if bundle_path.is_file():
                bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
                if isinstance(bundle, dict) and isinstance(bundle.get("frames"), list):
                    frames = bundle["frames"]
        except Exception:
            frames = None
    if not isinstance(frames, list):
        return []
    max_frames = int(_limits.VISUAL_QA_REPORT_MAX_FRAMES)
    out: List[Dict[str, Any]] = []
    for item in frames[:max_frames]:
        if not isinstance(item, dict):
            continue
        out.append({
            "state": item.get("state"),
            "label": item.get("label"),
            "path": item.get("path"),
            "width": item.get("width"),
            "height": item.get("height"),
            "sha256": item.get("sha256"),
        })
    return out


def _extract_l1_verdict(visual_report: Dict[str, Any]) -> Tuple[bool, List[str]]:
    report = visual_report if isinstance(visual_report, dict) else {}
    passed = report.get("passed")
    if passed is None:
        passed = report.get("l1_passed")
    checks = report.get("checks") if isinstance(report.get("checks"), dict) else {}
    if passed is None and isinstance(checks, dict):
        passed = checks.get("passed")
    failed = report.get("failed_checks")
    if not isinstance(failed, list) and isinstance(checks, dict):
        failed = checks.get("failed_checks")
    failed_list = [str(x) for x in failed] if isinstance(failed, list) else []
    return bool(passed is True), failed_list


def _extract_vlm_review(visual_report: Dict[str, Any], verify_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for source in (visual_report, verify_payload):
        if not isinstance(source, dict):
            continue
        for key in ("visual_vlm_review", "vlm_review", "visual_review", "vlm"):
            value = source.get(key)
            if isinstance(value, dict) and (
                value.get("visual_vlm_status")
                or value.get("scores")
                or value.get("defects")
            ):
                return value
    return None


def _synthetic_gate(l1_passed: bool, visual_round: int, max_rounds: int) -> VisualGateDecision:
    if l1_passed:
        return VisualGateDecision(
            action="pass",
            blocking=False,
            disposition_required=False,
            reason="visual_l1_passed_no_vlm",
            visual_round=visual_round,
            max_polish_rounds=max_rounds,
            p0_count=0,
            p1_count=0,
            p2_count=0,
        )
    return VisualGateDecision(
        action="rework",
        blocking=True,
        disposition_required=False,
        reason="visual_l1_failed",
        visual_round=visual_round,
        max_polish_rounds=max_rounds,
        p0_count=0,
        p1_count=0,
        p2_count=0,
    )


def _evaluate_polish_gate(
    vlm_review: Optional[Dict[str, Any]],
    *,
    l1_passed: bool,
    visual_round: int,
    previous_rounds: Sequence[Any],
    max_rounds: int,
) -> VisualGateDecision:
    if isinstance(vlm_review, dict) and vlm_review:
        return evaluate_visual_review_gate(
            vlm_review,
            visual_round=visual_round,
            previous_rounds=previous_rounds,
            l1_passed=l1_passed,
            max_polish_rounds=max_rounds,
        )
    return _synthetic_gate(l1_passed, visual_round, max_rounds)


def _round_summary_visual(visual_report: Dict[str, Any]) -> Dict[str, Any]:
    passed, failed = _extract_l1_verdict(visual_report)
    gate = visual_report.get("visual_gate_decision") if isinstance(visual_report.get("visual_gate_decision"), dict) else {}
    vlm = visual_report.get("visual_vlm_review") if isinstance(visual_report.get("visual_vlm_review"), dict) else {}
    return {
        "l1_passed": passed,
        "failed_checks": failed,
        "visual_vlm_status": vlm.get("visual_vlm_status") or visual_report.get("visual_vlm_status") or "",
        "gate_action": gate.get("action"),
        "gate_reason": gate.get("reason"),
        "p0_count": gate.get("p0_count"),
        "p1_count": gate.get("p1_count"),
        "mean_score": gate.get("mean_score"),
        "summary": _limits.clip_head_tail(
            str(visual_report.get("summary") or vlm.get("summary") or ""),
            int(_limits.VISUAL_POLISH_SUMMARY_CHARS),
        ),
    }


def run_visual_polish_loop(
    logic_green_baseline: Any = None,
    visual_style_contract: Optional[Dict[str, Any]] = None,
    initial_visual_report: Optional[Dict[str, Any]] = None,
    polish_producer: Optional[Callable[..., Any]] = None,
    verify_logic_and_visual: Optional[Callable[..., Any]] = None,
    *,
    max_rounds: Optional[int] = None,
    engine: Optional[str] = None,
    workspace: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    visual_round_offset: int = 0,
    previous_rounds: Optional[Sequence[Any]] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Run the bounded VISUAL-POLISH loop with atomic rollback and convergence guards.

    Callback protocols (flexible via signature introspection):
    - ``polish_producer(payload)`` -> dict with ``files``/``new_files`` mapping
      ``{rel_path: new_text_content}`` (optionally ``changed_paths``/``summary``/``abort``);
    - ``verify_logic_and_visual(workspace, ...)`` -> dict with
      ``logic_ok: bool`` and ``visual_report: dict`` (L1 ``passed``/``failed_checks`` and/or
      ``visual_vlm_review`` / ``visual_gate_decision``), optionally ``logic_errors``.
    """
    if not callable(polish_producer) or not callable(verify_logic_and_visual):
        raise ValueError("run_visual_polish_loop 需要可调用的 polish_producer 与 verify_logic_and_visual")
    initial_report = copy.deepcopy(initial_visual_report) if isinstance(initial_visual_report, dict) else {}
    engine_id = str(engine or initial_report.get("engine") or "html5-web").strip() or "html5-web"
    contract = dict(visual_style_contract or {}) if isinstance(visual_style_contract, dict) else {}
    raw_max_rounds = (
        int(_limits.VISUAL_POLISH_MAX_ROUNDS) if max_rounds is None else int(max_rounds)
    )
    max_rounds_value = max(0, min(raw_max_rounds, int(_limits.VISUAL_VLM_HARD_MAX_ROUNDS)))
    baseline_snapshot_dir, baseline_meta = _extract_baseline(logic_green_baseline, workspace)

    ws = Path(workspace) if workspace is not None else None
    if ws is None:
        ws = Path(tempfile.mkdtemp(prefix="se-visual-polish-ws-"))
        if baseline_snapshot_dir is not None:
            shutil.copytree(
                baseline_snapshot_dir, ws, ignore=_SNAPSHOT_IGNORE, dirs_exist_ok=True
            )
    else:
        if not ws.exists():
            if baseline_snapshot_dir is not None:
                shutil.copytree(
                    baseline_snapshot_dir, ws, ignore=_SNAPSHOT_IGNORE, dirs_exist_ok=True
                )
            else:
                ws.mkdir(parents=True, exist_ok=True)
        elif baseline_snapshot_dir is not None and not any(ws.iterdir()):
            shutil.copytree(
                baseline_snapshot_dir, ws, ignore=_SNAPSHOT_IGNORE, dirs_exist_ok=True
            )

    backup_tmp = Path(tempfile.mkdtemp(prefix="se-visual-polish-baseline-"))
    backup_dir = backup_tmp / "baseline"
    history: List[Dict[str, Any]] = []
    previous_vlm_rounds: List[Any] = list(previous_rounds or [])
    accepted = False
    accepted_round: Optional[int] = None
    accepted_report: Optional[Dict[str, Any]] = None
    disposition_required = False
    final_status = "not_started"
    reason = ""
    rollback_reason = ""
    rounds_attempted = 0
    current_report = copy.deepcopy(initial_report)
    last_attempt_report: Dict[str, Any] = copy.deepcopy(initial_report)

    def _emit(event: Dict[str, Any]) -> None:
        if callable(progress_cb):
            try:
                progress_cb(event)
            except Exception:
                pass

    try:
        _snapshot_workspace(ws, backup_dir)
        if max_rounds_value <= 0:
            return {
                "schema_version": VISUAL_POLISH_SCHEMA_VERSION,
                "status": "skipped",
                "accepted": False,
                "accepted_round": None,
                "rounds_attempted": 0,
                "max_rounds": 0,
                "disposition_required": False,
                "blocking": True,
                "reason": "visual_polish_zero_rounds",
                "rollback_reason": "",
                "polish_history": [],
                "before_after_frames": {
                    "before": _frames_summary(initial_report),
                    "after": _frames_summary(initial_report),
                    "baseline_restored": True,
                    "selected_after": "baseline",
                },
                "final_visual_report": None,
                "best_safe_visual_report": _safe_json(initial_report),
                "last_attempted_visual_report": None,
                "baseline": baseline_meta,
                "workspace": str(ws),
            }

        for round_index in range(1, max_rounds_value + 1):
            rounds_attempted = round_index
            _emit({
                "stage": "visual_polish",
                "status": "running",
                "round": round_index,
                "max_rounds": max_rounds_value,
                "label": f"正在执行表现层视觉打磨第 {round_index}/{max_rounds_value} 轮",
            })
            round_entry: Dict[str, Any] = {
                "round": round_index,
                "engine": engine_id,
                "accepted": False,
                "logic_ok": None,
                "write_scope_ok": None,
                "status": "started",
            }
            source_files = collect_visual_polish_source_files(ws, engine_id)
            prompt = build_visual_polish_prompt(
                engine_id,
                contract,
                current_report,
                source_files,
                round_index=round_index,
            )
            payload: Dict[str, Any] = {
                "round_index": round_index,
                "max_rounds": max_rounds_value,
                "engine": engine_id,
                "workspace": str(ws),
                "visual_style_contract": contract,
                "initial_visual_report": initial_report,
                "current_visual_report": current_report,
                "failed_checks": list(current_report.get("failed_checks") or []),
                "rework_guidance": list(current_report.get("visual_rework_guidance") or []),
                "allowed_write_scope": {
                    "engine_family": _normalize_engine_family(engine_id),
                    "web_rules": (
                        "game/styles.css; game/index.html; game/assets/art/*; "
                        "game/src/modules/*render*|*view*|*vfx*"
                    ),
                    "godot_rules": (
                        "game/assets/art/*; game/resources/theme*; *.gdshader; *.tres; "
                        "game/scenes/*.tscn; visual *.gd"
                    ),
                },
                "source_files": source_files,
                "prompt": prompt,
                "history": copy.deepcopy(history),
                "baseline": baseline_meta,
            }
            try:
                producer_out = _call_producer(polish_producer, payload)
            except Exception as exc:
                err_text = _limits.clip_head_tail(
                    f"{type(exc).__name__}: {exc}", int(_limits.VISUAL_POLISH_REASON_CHARS)
                )
                round_entry.update({
                    "status": "producer_exception",
                    "reason": err_text,
                    "rollback_reason": err_text,
                })
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "error"
                reason = "producer_exception"
                rollback_reason = err_text
                last_attempt_report = current_report
                break

            producer_dict = _safe_json(producer_out) if isinstance(producer_out, dict) else {}
            if producer_out is not None and not isinstance(producer_out, dict):
                producer_dict = {}
            if producer_dict.get("abort"):
                abort_reason = _limits.clip_head_tail(
                    str(producer_dict.get("reason") or "producer_abort"),
                    int(_limits.VISUAL_POLISH_REASON_CHARS),
                )
                round_entry.update({
                    "status": "aborted",
                    "reason": abort_reason,
                    "rollback_reason": abort_reason,
                })
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "aborted"
                reason = abort_reason
                rollback_reason = abort_reason
                last_attempt_report = current_report
                break

            files_in: Optional[Dict[str, Any]] = None
            for key in ("files", "new_files", "updated_files", "changed_files"):
                candidate = producer_dict.get(key)
                if isinstance(candidate, dict):
                    files_in = candidate
                    break
            if files_in is None and producer_dict:
                path_like = all(
                    isinstance(k, str)
                    and ("/" in k or k.endswith((
                        ".css", ".html", ".js", ".mjs", ".ts", ".gd",
                        ".tres", ".tscn", ".gdshader", ".svg", ".png",
                    )))
                    for k in producer_dict.keys()
                )
                if path_like:
                    files_in = producer_dict
            changed_raw: List[str] = []
            if isinstance(files_in, dict):
                changed_raw.extend(str(k) for k in files_in.keys())
            for key in ("changed_paths", "deleted_paths"):
                extra = producer_dict.get(key)
                if isinstance(extra, list):
                    changed_raw.extend(str(p) for p in extra)
            if not changed_raw:
                no_change_reason = _limits.clip_head_tail(
                    str(producer_dict.get("reason") or producer_dict.get("summary") or "no_changes"),
                    int(_limits.VISUAL_POLISH_REASON_CHARS),
                )
                round_entry.update({"status": "no_candidate", "reason": no_change_reason})
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "no_candidate"
                reason = no_change_reason
                last_attempt_report = current_report
                break

            new_files: Dict[str, Any] = {}
            if isinstance(files_in, dict):
                for raw_path, raw_content in files_in.items():
                    norm, err = _normalize_rel_path(raw_path)
                    if err:
                        new_files[str(raw_path)] = _target_to_text(raw_content)
                    else:
                        new_files[norm] = _target_to_text(raw_content)
            base_files: Dict[str, Any] = {}
            for raw_path in changed_raw:
                norm, err = _normalize_rel_path(raw_path)
                if err or not norm:
                    continue
                if norm not in base_files:
                    base_files[norm] = _read_workspace_text(ws, norm)

            scope = validate_visual_polish_write_scope(
                engine_id, changed_raw, base_files, new_files
            )
            round_entry["write_scope_ok"] = bool(scope.get("ok"))
            round_entry["changed_paths"] = list(scope.get("changed_paths") or [])
            if not scope.get("ok"):
                err_text = _limits.clip_head_tail(
                    "; ".join(str(e) for e in (scope.get("errors") or [])),
                    int(_limits.VISUAL_POLISH_REASON_CHARS),
                )
                round_entry.update({
                    "status": "write_scope_rejected",
                    "rollback_reason": err_text,
                    "write_scope_violations": _safe_json(scope.get("violations") or []),
                })
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "write_scope_rejected"
                reason = "write_scope_violation"
                rollback_reason = "write_scope_violation:" + err_text
                last_attempt_report = current_report
                break

            # Write candidate files into the isolated workspace (paths already validated).
            try:
                ws_root = ws.resolve()
                for rel_path, content in new_files.items():
                    norm, err = _normalize_rel_path(rel_path)
                    if err or not norm or content is None:
                        continue
                    target = (ws / norm).resolve()
                    if not str(target).lower().startswith(str(ws_root).lower()):
                        raise ValueError(f"write escaped workspace: {rel_path}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
            except Exception as exc:
                err_text = _limits.clip_head_tail(
                    f"write_failed:{type(exc).__name__}:{exc}",
                    int(_limits.VISUAL_POLISH_REASON_CHARS),
                )
                round_entry.update({"status": "rolled_back", "rollback_reason": err_text})
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "rolled_back"
                reason = "workspace_write_failed"
                rollback_reason = err_text
                last_attempt_report = current_report
                break

            verify_payload = {
                "round_index": round_index,
                "engine": engine_id,
                "visual_style_contract": contract,
                "changed_paths": list(scope.get("changed_paths") or []),
                "new_files": sorted(new_files.keys()),
                "initial_visual_report": initial_report,
                "current_visual_report": current_report,
                "history": copy.deepcopy(history),
                "baseline": baseline_meta,
            }
            try:
                verify_out = _call_verifier(verify_logic_and_visual, ws, verify_payload)
            except Exception as exc:
                err_text = _limits.clip_head_tail(
                    f"verify_exception:{type(exc).__name__}:{exc}",
                    int(_limits.VISUAL_POLISH_REASON_CHARS),
                )
                round_entry.update({
                    "status": "rolled_back",
                    "logic_ok": False,
                    "rollback_reason": err_text,
                })
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "rolled_back"
                reason = "logic_verification_exception"
                rollback_reason = err_text
                last_attempt_report = current_report
                break

            verify_dict = _safe_json(verify_out) if isinstance(verify_out, dict) else {}
            logic_ok = verify_dict.get("logic_ok")
            if logic_ok is None:
                logic_ok = verify_dict.get("logic_passed")
            logic_ok = bool(logic_ok) if isinstance(logic_ok, bool) else False
            raw_logic_errors = verify_dict.get("logic_errors")
            if not isinstance(raw_logic_errors, list):
                raw_logic_errors = verify_dict.get("errors") if isinstance(verify_dict.get("errors"), list) else []
            logic_errors = [
                _limits.clip_head_tail(str(e), int(_limits.VISUAL_POLISH_REASON_CHARS))
                for e in raw_logic_errors[: int(_limits.VISUAL_POLISH_VERIFY_ERRORS_MAX)]
            ]
            visual_report = verify_dict.get("visual_report")
            if not isinstance(visual_report, dict):
                visual_report = verify_dict.get("final_visual_report")
            if not isinstance(visual_report, dict):
                visual_report = verify_dict.get("visual")
            if not isinstance(visual_report, dict):
                visual_report = {}
            round_entry["logic_ok"] = logic_ok
            round_entry["logic_errors"] = logic_errors
            round_entry["visual_summary"] = (
                _round_summary_visual(visual_report) if visual_report else {}
            )
            if not logic_ok or not visual_report:
                rollback_text = (
                    "logic_regression: " + "; ".join(logic_errors)
                    if not logic_ok
                    else "visual_verification_missing"
                )
                rollback_text = _limits.clip_head_tail(
                    rollback_text, int(_limits.VISUAL_POLISH_REASON_CHARS)
                )
                round_entry.update({
                    "status": "rolled_back",
                    "accepted": False,
                    "rollback_reason": rollback_text,
                })
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "rolled_back"
                reason = "logic_regression" if not logic_ok else "visual_verification_missing"
                rollback_reason = rollback_text
                last_attempt_report = visual_report or current_report
                break

            last_attempt_report = visual_report
            l1_passed, failed_checks = _extract_l1_verdict(visual_report)
            vlm_review = _extract_vlm_review(visual_report, verify_dict)
            visual_round = round_index + int(visual_round_offset or 0)
            gate = _evaluate_polish_gate(
                vlm_review,
                l1_passed=l1_passed,
                visual_round=visual_round,
                previous_rounds=previous_vlm_rounds,
                max_rounds=max_rounds_value,
            )
            gate_dict = gate.model_dump(mode="json") if hasattr(gate, "model_dump") else _safe_json(gate)
            p0_count = int(getattr(gate, "p0_count", 0) or 0)
            p1_count = int(getattr(gate, "p1_count", 0) or 0)
            p2_count = int(getattr(gate, "p2_count", 0) or 0)
            round_entry.update({
                "l1_passed": bool(l1_passed),
                "failed_checks": failed_checks,
                "visual_passed": bool(
                    l1_passed
                    and not gate.blocking
                    and not gate.disposition_required
                    and p0_count == 0
                ),
                "gate_action": gate.action,
                "gate_reason": gate.reason,
                "p0_count": p0_count,
                "p1_count": p1_count,
                "p2_count": p2_count,
                "mean_score": gate.mean_score,
                "score_gain": gate.score_gain,
                "visual_vlm_status": (
                    str(vlm_review.get("visual_vlm_status") or "")
                    if isinstance(vlm_review, dict)
                    else ""
                ),
                "visual_gate_decision": gate_dict,
                "frames": _frames_summary(visual_report),
            })
            if isinstance(vlm_review, dict) and vlm_review:
                previous_vlm_rounds.append(copy.deepcopy(vlm_review))

            if l1_passed and p0_count == 0 and not gate.blocking and not gate.disposition_required:
                accepted = True
                accepted_round = round_index
                accepted_report = visual_report
                round_entry.update({
                    "status": "accepted",
                    "accepted": True,
                    "visual_passed": True,
                })
                history.append(round_entry)
                final_status = "passed"
                reason = str(gate.reason or "visual_polish_passed")
                disposition_required = False
                break

            if gate.disposition_required:
                rollback_text = _limits.clip_head_tail(
                    f"disposition_required:{gate.reason}",
                    int(_limits.VISUAL_POLISH_REASON_CHARS),
                )
                round_entry.update({
                    "status": "disposition_required",
                    "accepted": False,
                    "rollback_reason": rollback_text,
                })
                history.append(round_entry)
                _restore_workspace(ws, backup_dir)
                final_status = "disposition_required"
                reason = str(gate.reason or "visual_disposition_required")
                rollback_reason = rollback_text
                disposition_required = True
                break

            round_entry["status"] = "visual_failed"
            round_entry["accepted"] = False
            history.append(round_entry)
            current_report = visual_report
            if round_index >= max_rounds_value:
                limit_reason = "visual_l1_failed" if not l1_passed else str(
                    gate.reason or "visual_polish_budget_exhausted"
                )
                rollback_text = _limits.clip_head_tail(
                    f"max_rounds_reached:{limit_reason}",
                    int(_limits.VISUAL_POLISH_REASON_CHARS),
                )
                round_entry.update({
                    "rollback_reason": rollback_text,
                    "restored_baseline": True,
                })
                _restore_workspace(ws, backup_dir)
                final_status = "disposition_required"
                reason = limit_reason
                rollback_reason = rollback_text
                disposition_required = True
                break
    finally:
        shutil.rmtree(backup_tmp, ignore_errors=True)

    if final_status == "not_started":
        final_status = "disposition_required" if current_report else "skipped"
        disposition_required = True

    history_cap = int(_limits.VISUAL_POLISH_HISTORY_MAX)
    history_out = history[:history_cap]
    if accepted:
        after_frames = _frames_summary(accepted_report or {})
        after_source = "accepted"
        baseline_restored = False
    elif final_status == "disposition_required" or final_status in (
        "rolled_back",
        "write_scope_rejected",
        "error",
        "aborted",
        "no_candidate",
    ):
        after_frames = _frames_summary(last_attempt_report)
        after_source = "last_attempted"
        baseline_restored = True
    else:
        after_frames = _frames_summary(initial_report)
        after_source = "baseline"
        baseline_restored = True
    if baseline_restored and not after_frames:
        after_frames = _frames_summary(initial_report)

    result: Dict[str, Any] = {
        "schema_version": VISUAL_POLISH_SCHEMA_VERSION,
        "engine": engine_id,
        "status": final_status,
        "accepted": bool(accepted),
        "accepted_round": accepted_round,
        "rounds_attempted": rounds_attempted,
        "max_rounds": max_rounds_value,
        "disposition_required": bool(disposition_required),
        "blocking": bool(not accepted),
        "reason": _limits.clip_head_tail(reason, int(_limits.VISUAL_POLISH_REASON_CHARS)),
        "rollback_reason": _limits.clip_head_tail(
            rollback_reason, int(_limits.VISUAL_POLISH_REASON_CHARS)
        ),
        "polish_history": _safe_json(history_out),
        "before_after_frames": {
            "before": _frames_summary(initial_report),
            "after": after_frames,
            "baseline_restored": baseline_restored,
            "selected_after": after_source,
        },
        "final_visual_report": _safe_json(accepted_report) if accepted else None,
        "best_safe_visual_report": _safe_json(
            accepted_report if accepted else initial_report
        ),
        "last_attempted_visual_report": None if accepted else _safe_json(last_attempt_report),
        "baseline": baseline_meta,
        "workspace": str(ws),
        "output_dir": str(output_dir) if output_dir is not None else None,
    }
    return result


__all__ = [
    "VISUAL_POLISH_GATE_ENV",
    "VISUAL_POLISH_SCHEMA_VERSION",
    "build_visual_polish_prompt",
    "collect_visual_polish_source_files",
    "run_visual_polish_loop",
    "validate_visual_polish_write_scope",
    "visual_polish_v1_enabled",
]

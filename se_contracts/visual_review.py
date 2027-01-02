"""多模态 VLM 视觉评审契约、5 维低维 Rubric、P0/P1/P2 分级与 5 道防死循环硬护栏（Item 46 Phase 2）。

单一事实源（供 ``se_contracts/level2_qa.py`` 与 ``execution_plane/_merger_qa_final.py`` 共用）：
1. 图像预处理（``prepare_visual_frame_attachments``）：按 ``se_contracts/limits.py`` 上限
   读取并可选缩放关键帧 PNG（Pillow 可用时等比压缩，无 Pillow 时纯标准库读取 IHDR 安全有界传递）；
2. 5 维低维 Rubric 提示构造（``build_visual_review_messages``）：锚定 ``visual_style_contract``
   与 L1 确定性 8 项视觉报告，禁止对极简题材强加无关装饰，禁止脱离画面坐标空谈；
3. 响应解析与自动降级（``parse_visual_review_response``）：凡声称 ``P0_BLOCKER`` 但缺失
   有效 ``frame`` 或缺失合法归一化 ``region_bbox_norm``（``0<=x1<x2<=1, 0<=y1<y2<=1``）的
   笼统抱怨，解析层自动降级为 ``P2_ADVISORY`` 并标记 ``downgraded_from_p0_reason``；
4. 5 道防死循环硬护栏（``evaluate_visual_review_gate``）：
   - 护栏 1：严重度硬分流（P0 阻断、P1 仅首轮有余可选打磨、P2 永不阻断不返工）；
   - 护栏 2：视觉返工默认上限 2 轮（硬顶 ``VISUAL_VLM_HARD_MAX_ROUNDS = 3``）；
   - 护栏 3：单调收敛熔断（P0 数未降且均分提升 < 0.3 立即熔断转人工裁决）；
   - 护栏 4：超限仍 P0 转 ``WAITING_DISPOSITION`` 人工裁决（附对比截图与缺陷清单）；
   - 护栏 5：非视觉模型/传输失败返回 ``NO_VERDICT_UNAVAILABLE`` / ``NO_VERDICT_TRANSPORT``，
     不假绿、不死循环、保留 L1 硬门结论并推荐人工目视抽检。
"""

from __future__ import annotations

import base64
import io
import json
import math
import struct
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from . import limits

try:  # Pillow 仅作可选缩放压缩加速；缺失时安全退回纯标准库 IHDR 检查。
    from PIL import Image as _PILImage  # type: ignore
except Exception:  # pragma: no cover
    _PILImage = None

VISUAL_REVIEW_SCHEMA_VERSION = "visual_review/v1"

VISUAL_RUBRIC_DIMENSIONS: Tuple[str, ...] = (
    "layout_hierarchy",
    "occlusion_and_clipping",
    "theme_and_palette_coherence",
    "readability_and_legibility",
    "feedback_and_polish",
)

VISUAL_DEFECT_SEVERITIES: Tuple[str, ...] = (
    "P0_BLOCKER",
    "P1_MAJOR",
    "P2_ADVISORY",
)

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_SEVERITY_ALIASES: Dict[str, str] = {
    "P0": "P0_BLOCKER",
    "P0_BLOCKER": "P0_BLOCKER",
    "BLOCKER": "P0_BLOCKER",
    "CRITICAL": "P0_BLOCKER",
    "SEVERE": "P0_BLOCKER",
    "P1": "P1_MAJOR",
    "P1_MAJOR": "P1_MAJOR",
    "MAJOR": "P1_MAJOR",
    "HIGH": "P1_MAJOR",
    "MEDIUM": "P1_MAJOR",
    "P2": "P2_ADVISORY",
    "P2_ADVISORY": "P2_ADVISORY",
    "ADVISORY": "P2_ADVISORY",
    "MINOR": "P2_ADVISORY",
    "LOW": "P2_ADVISORY",
    "SUGGESTION": "P2_ADVISORY",
    "INFO": "P2_ADVISORY",
}


class VisualDefect(BaseModel):
    model_config = ConfigDict(extra="allow")

    severity: str = "P2_ADVISORY"
    dimension: str = "layout_hierarchy"
    frame: str = ""
    region_bbox_norm: Optional[List[float]] = None
    issue: str = ""
    target_file_hint: str = ""
    concrete_fix: str = ""
    downgraded_from_p0_reason: str = ""


class VisualReviewResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: str = VISUAL_REVIEW_SCHEMA_VERSION
    visual_vlm_status: str = "NO_VERDICT_UNAVAILABLE"
    reviewer_model: str = ""
    verdict: str = "NO_VERDICT"
    scores: Dict[str, float] = Field(default_factory=dict)
    mean_score: Optional[float] = None
    defects: List[VisualDefect] = Field(default_factory=list)
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    downgraded_p0_count: int = 0
    summary: str = ""
    screenshots: List[Dict[str, Any]] = Field(default_factory=list)
    human_spot_check_recommended: bool = False
    fallback_models_tried: List[str] = Field(default_factory=list)


class VisualGateDecision(BaseModel):
    model_config = ConfigDict(extra="allow")

    action: str = "pass"
    blocking: bool = False
    disposition_required: bool = False
    reason: str = ""
    visual_round: int = 0
    max_polish_rounds: int = limits.VISUAL_VLM_MAX_POLISH_ROUNDS
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    downgraded_p0_count: int = 0
    mean_score: Optional[float] = None
    previous_p0_count: Optional[int] = None
    previous_mean_score: Optional[float] = None
    score_gain: Optional[float] = None
    rework_guidance: List[Dict[str, Any]] = Field(default_factory=list)


def _as_dict(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            data = dump(mode="json")
            return data if isinstance(data, dict) else {}
        except TypeError:
            try:
                data = dump()
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
    return {}


def _read_png_dimensions(png_bytes: bytes) -> Tuple[int, int]:
    """Read (width, height) from PNG IHDR header using pure stdlib."""
    if len(png_bytes) >= 24 and png_bytes.startswith(_PNG_SIG) and png_bytes[12:16] == b"IHDR":
        try:
            w, h = struct.unpack(">II", png_bytes[16:24])
            return max(0, int(w)), max(0, int(h))
        except struct.error:
            return 0, 0
    return 0, 0


def _downscale_png_if_needed(
    png_bytes: bytes,
    *,
    max_edge_px: int,
    max_single_bytes: int,
) -> Tuple[bytes, int, int, bool]:
    """Resize/re-encode PNG when Pillow is available and edge/bytes exceed limits."""
    orig_w, orig_h = _read_png_dimensions(png_bytes)
    if _PILImage is None:
        return png_bytes, orig_w, orig_h, False
    try:
        with _PILImage.open(io.BytesIO(png_bytes)) as im:
            w, h = im.size
            orig_w, orig_h = int(w), int(h)
            edge = max(w, h)
            need_resize = edge > max_edge_px > 0
            need_shrink = len(png_bytes) > max_single_bytes > 0
            if not need_resize and not need_shrink:
                return png_bytes, orig_w, orig_h, False
            work = im.convert("RGB") if im.mode not in ("RGB", "RGBA") else im.copy()
            resample = getattr(getattr(_PILImage, "Resampling", _PILImage), "LANCZOS", 1)
            cur_edge = max_edge_px if need_resize else edge
            resized = False
            best_bytes = png_bytes
            best_w, best_h = orig_w, orig_h
            for _step in range(4):
                if cur_edge > 0 and max(work.size) > cur_edge:
                    scale = float(cur_edge) / float(max(work.size))
                    nw = max(1, int(round(work.size[0] * scale)))
                    nh = max(1, int(round(work.size[1] * scale)))
                    candidate_img = work.resize((nw, nh), resample)
                    resized = True
                else:
                    candidate_img = work
                buf = io.BytesIO()
                candidate_img.save(buf, format="PNG", optimize=True)
                encoded = buf.getvalue()
                if len(encoded) < len(best_bytes) or resized:
                    best_bytes = encoded
                    best_w, best_h = int(candidate_img.size[0]), int(candidate_img.size[1])
                if max_single_bytes <= 0 or len(best_bytes) <= max_single_bytes:
                    break
                cur_edge = max(128, int(max(best_w, best_h) * 0.75))
            return best_bytes, best_w, best_h, resized
    except Exception:
        return png_bytes, orig_w, orig_h, False


def prepare_visual_frame_attachments(
    capture_bundle: Any,
    *,
    max_frames: Optional[int] = None,
    max_edge_px: Optional[int] = None,
    max_total_bytes: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Load and bound keyframe PNG screenshots from a ``VisualCaptureBundle`` (or dict)."""
    bundle = _as_dict(capture_bundle)
    raw_frames = bundle.get("frames")
    if not isinstance(raw_frames, list) or not raw_frames:
        return []

    frame_cap = max(
        1,
        min(
            int(limits.VISUAL_VLM_MAX_FRAMES),
            int(max_frames if max_frames is not None else limits.VISUAL_VLM_MAX_FRAMES),
        ),
    )
    edge_cap = max(
        64,
        int(max_edge_px if max_edge_px is not None else limits.VISUAL_VLM_IMAGE_MAX_EDGE_PX),
    )
    total_budget = max(
        1024,
        int(max_total_bytes if max_total_bytes is not None else limits.VISUAL_VLM_MAX_TOTAL_BYTES),
    )
    single_cap = min(total_budget, int(limits.VISUAL_VLM_MAX_SINGLE_IMAGE_BYTES))

    attachments: List[Dict[str, Any]] = []
    used_bytes = 0
    for idx, raw_frame in enumerate(raw_frames[:frame_cap], start=1):
        frame = _as_dict(raw_frame)
        if not frame:
            continue
        state = str(frame.get("state") or f"frame_{idx}").strip()
        path_str = str(frame.get("path") or "").strip()
        png_bytes: Optional[bytes] = None
        if path_str:
            p = Path(path_str)
            try:
                if p.is_file():
                    png_bytes = p.read_bytes()
            except OSError:
                png_bytes = None
        if png_bytes is None and frame.get("png_base64"):
            try:
                png_bytes = base64.b64decode(str(frame.get("png_base64")))
            except Exception:
                png_bytes = None
        if not png_bytes:
            continue

        remaining = total_budget - used_bytes
        if remaining <= 0 and attachments:
            break
        per_frame_cap = min(single_cap, remaining) if remaining > 0 else single_cap
        out_bytes, out_w, out_h, resized = _downscale_png_if_needed(
            png_bytes,
            max_edge_px=edge_cap,
            max_single_bytes=per_frame_cap,
        )
        if not out_w or not out_h:
            out_w = int(frame.get("width") or 0)
            out_h = int(frame.get("height") or 0)
        if attachments and used_bytes + len(out_bytes) > total_budget:
            continue
        if not attachments and len(out_bytes) > total_budget:
            # 至少尝试保留首帧（若无 Pillow 无法继续缩小，仍按单图上限拦截超巨图）
            if len(out_bytes) > total_budget * 2:
                continue
        used_bytes += len(out_bytes)
        b64 = base64.b64encode(out_bytes).decode("ascii")
        label = f"{idx:02d}_{state}"
        attachments.append(
            {
                "label": label,
                "state": state,
                "path": path_str,
                "mime_type": "image/png",
                "data_url": f"data:image/png;base64,{b64}",
                "width": out_w,
                "height": out_h,
                "bytes": len(out_bytes),
                "resized": bool(resized),
                "canvas_stats": dict(frame.get("canvas_stats") or {}),
            }
        )
    return attachments


def normalize_image_attachment_to_block(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Convert an attachment dict (or raw OpenAI image_url block) to an image_url content block."""
    if not isinstance(item, dict):
        return None
    if item.get("type") == "image_url":
        img_obj = item.get("image_url")
        url = img_obj.get("url") if isinstance(img_obj, dict) else img_obj
        if isinstance(url, str) and url.strip():
            return {"type": "image_url", "image_url": {"url": url.strip()}}
        return None
    url = str(item.get("data_url") or item.get("url") or "").strip()
    if not url and item.get("base64"):
        mime = str(item.get("mime_type") or "image/png").strip() or "image/png"
        url = f"data:{mime};base64,{str(item['base64']).strip()}"
    if not url:
        return None
    return {"type": "image_url", "image_url": {"url": url}}


def _compact_l1_summary(l1_report: Any) -> Dict[str, Any]:
    data = _as_dict(l1_report)
    if not data:
        return {}
    records = data.get("check_records") or (data.get("checks") or {}).get("check_records") or []
    compact_records: List[Dict[str, Any]] = []
    if isinstance(records, list):
        for rec in records:
            r = _as_dict(rec)
            if not r:
                continue
            compact_records.append(
                {
                    "check_id": r.get("check_id"),
                    "passed": r.get("passed"),
                    "violations_count": len(r.get("violations") or []),
                }
            )
    return {
        "captured": bool(data.get("captured")),
        "passed": data.get("passed"),
        "failed_checks": list(data.get("failed_checks") or []),
        "checks": compact_records,
    }


def _compact_visual_contract(contract: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(contract, dict):
        return {}
    keep = (
        "schema_version",
        "render_mode",
        "render_mode_rationale",
        "palette_tokens",
        "contrast_baseline",
        "layout_spec",
        "typography",
        "layer_z_order",
        "motion_feedback",
    )
    return {k: contract[k] for k in keep if k in contract}


def build_visual_review_messages(
    attachments: Sequence[Dict[str, Any]],
    *,
    visual_style_contract: Optional[Dict[str, Any]] = None,
    l1_report: Optional[Any] = None,
    game_context: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Build low-dimensional multimodal visual-review messages anchored to Visual Style Contract."""
    sys_prompt = (
        "你是独立 2D 游戏视觉质量评审员（Visual VLM QA）。你将看到按顺序附带的真实游戏运行关键帧截图，"
        "以及该游戏冻结的 visual_style_contract（单一视觉事实源）和 L1 确定性像素/几何检查摘要。\n"
        "【核心评审纪律】\n"
        "1. 严格以 visual_style_contract 为准：若契约指定极简/几何/仪器/高留白风格，严禁以「画面简洁/元素少」判缺陷，"
        "严禁要求堆砌无关装饰或花哨粒子；只评价画面是否忠实、清晰、协调、无硬伤。\n"
        "2. 采信 L1 确定性遥测：不要凭空编造未出现在图片中的对比度或坐标。\n"
        "3. 5 维低维 Rubric（每项 1~5 分，1=严重不可用，3=及格，5=精良）：\n"
        "   - layout_hierarchy（构图与视觉焦点层级）\n"
        "   - occlusion_and_clipping（重叠遮挡、错位、拉伸畸变与残影）\n"
        "   - theme_and_palette_coherence（页面壳/HUD/舞台/精灵风格与色板统一，无草图拼凑感）\n"
        "   - readability_and_legibility（文字与关键玩法状态清晰可读）\n"
        "   - feedback_and_polish（ready/playing/feedback/terminal 状态间视觉反馈清晰度与质感）\n"
        "4. 严重度严格三分级（严禁滥用 P0）：\n"
        "   - P0_BLOCKER：仅限客观可指认像素区域的严重硬伤（如核心判定区被误遮挡、资产明显拉伸变形或破图、"
        "关键文字低对比不可读、整块风格/色板严重撕裂、明显未完成草图占位）。"
        "每条 P0_BLOCKER 必须填写精确的 frame（来自 frames 清单的 label）和合法归一化坐标 "
        "region_bbox_norm=[x1,y1,x2,y2]（满足 0<=x1<x2<=1 且 0<=y1<y2<=1）；拿不出具体帧名与坐标的笼统意见不得标 P0。\n"
        "   - P1_MAJOR：明显粗糙或缺少交互反馈但可玩的问题。\n"
        "   - P2_ADVISORY：纯主观审美微调建议（不阻断发布）。\n"
        "5. 严格只输出一个合法 JSON 对象（schema_version=\"visual_review/v1\"），不要输出额外说明或 Markdown 代码块：\n"
        "{\"schema_version\":\"visual_review/v1\","
        "\"verdict\":\"PASS|REWORK_REQUIRED\","
        "\"scores\":{\"layout_hierarchy\":4,\"occlusion_and_clipping\":5,"
        "\"theme_and_palette_coherence\":4,\"readability_and_legibility\":5,\"feedback_and_polish\":4},"
        "\"defects\":[{\"severity\":\"P0_BLOCKER|P1_MAJOR|P2_ADVISORY\","
        "\"dimension\":\"occlusion_and_clipping\",\"frame\":\"01_ready\","
        "\"region_bbox_norm\":[0.2,0.2,0.8,0.8],"
        "\"issue\":\"客观问题描述\",\"target_file_hint\":\"game/src/modules/renderer.js\","
        "\"concrete_fix\":\"具体可执行修改指令\"}],"
        "\"summary\":\"一句话总结\"}"
    )

    frame_meta: List[Dict[str, Any]] = []
    image_blocks: List[Dict[str, Any]] = []
    for item in attachments:
        block = normalize_image_attachment_to_block(item)
        if block is None:
            continue
        frame_meta.append(
            {
                "index": len(frame_meta) + 1,
                "label": str(item.get("label") or item.get("state") or f"frame_{len(frame_meta) + 1}"),
                "state": str(item.get("state") or ""),
                "width": int(item.get("width") or 0),
                "height": int(item.get("height") or 0),
                "canvas_stats": item.get("canvas_stats") or {},
            }
        )
        image_blocks.append(block)

    payload: Dict[str, Any] = {
        "schema_version": VISUAL_REVIEW_SCHEMA_VERSION,
        "frames_order": frame_meta,
        "visual_style_contract": _compact_visual_contract(visual_style_contract),
        "l1_visual_summary": _compact_l1_summary(l1_report),
    }
    if isinstance(game_context, dict) and game_context:
        payload["game_context"] = {
            k: game_context[k]
            for k in ("project_id", "spec_version", "engine", "title")
            if k in game_context
        }

    text_body = json.dumps(payload, ensure_ascii=False)
    user_content: Any = (
        [{"type": "text", "text": text_body}, *image_blocks]
        if image_blocks
        else text_body
    )
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_content},
    ]


def _normalize_severity(raw: Any) -> str:
    key = str(raw or "").strip().upper().replace("-", "_").replace(" ", "_")
    return _SEVERITY_ALIASES.get(key, "P2_ADVISORY")


def _normalize_dimension(raw: Any) -> str:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in VISUAL_RUBRIC_DIMENSIONS:
        return key
    for dim in VISUAL_RUBRIC_DIMENSIONS:
        if dim in key or (key and key in dim):
            return dim
    return "layout_hierarchy"


def _validate_bbox_norm(raw: Any) -> Optional[List[float]]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    nums: List[float] = []
    for value in raw:
        if isinstance(value, bool):
            return None
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        nums.append(f)
    x1, y1, x2, y2 = nums
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        return None
    return [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]


def _match_valid_frame(raw_frame: Any, valid_frames: Optional[Iterable[str]]) -> str:
    text = str(raw_frame or "").strip()
    if not text:
        return ""
    if valid_frames is None:
        return text
    valid_list = [str(f).strip() for f in valid_frames if str(f).strip()]
    if not valid_list:
        return text
    low = text.lower()
    low_stem = Path(low).stem
    for cand in valid_list:
        clow = cand.lower()
        cstem = Path(clow).stem
        if low == clow or low_stem == cstem:
            return cand
        # 允许如 "ready" 匹配 "01_ready" 或 "01_ready.png"
        if cstem.endswith("_" + low_stem) or low_stem.endswith("_" + cstem):
            return cand
    return ""


def parse_visual_review_response(
    raw_parsed: Any,
    *,
    valid_frames: Optional[Sequence[str]] = None,
    reviewer_model: str = "",
    screenshots: Optional[Sequence[Dict[str, Any]]] = None,
    fallback_models_tried: Optional[Sequence[str]] = None,
) -> VisualReviewResult:
    """Parse VLM JSON into ``VisualReviewResult``, enforcing P0 frame+bbox downgrade guard."""
    obj = raw_parsed if isinstance(raw_parsed, dict) else {}
    raw_scores = obj.get("scores") if isinstance(obj.get("scores"), dict) else {}
    scores: Dict[str, float] = {}
    for dim in VISUAL_RUBRIC_DIMENSIONS:
        val = raw_scores.get(dim)
        if val is None or isinstance(val, bool):
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            scores[dim] = round(max(1.0, min(5.0, f)), 3)
    mean_score = (
        round(sum(scores.values()) / float(len(scores)), 4)
        if scores
        else None
    )

    raw_defects = obj.get("defects")
    if not isinstance(raw_defects, list):
        raw_defects = []

    defects: List[VisualDefect] = []
    downgraded_p0_count = 0
    max_defects = int(limits.VISUAL_VLM_MAX_DEFECTS)
    field_cap = int(limits.VISUAL_VLM_TEXT_FIELD_CHARS)

    for entry in raw_defects[:max_defects]:
        if not isinstance(entry, dict):
            continue
        sev = _normalize_severity(entry.get("severity"))
        dim = _normalize_dimension(entry.get("dimension"))
        raw_frame = str(entry.get("frame") or "").strip()
        matched_frame = _match_valid_frame(raw_frame, valid_frames)
        bbox = _validate_bbox_norm(entry.get("region_bbox_norm"))
        downgrade_reason = ""
        if sev == "P0_BLOCKER" and (not matched_frame or bbox is None):
            sev = "P2_ADVISORY"
            downgrade_reason = "missing_frame_or_bbox"
            downgraded_p0_count += 1
        issue = limits.clip_head_tail(
            str(entry.get("issue") or entry.get("description") or "").strip(),
            field_cap,
        )
        target_hint = limits.clip_head_tail(
            str(entry.get("target_file_hint") or entry.get("target_file") or "").strip(),
            field_cap,
        )
        concrete_fix = limits.clip_head_tail(
            str(entry.get("concrete_fix") or entry.get("fix_hint") or "").strip(),
            field_cap,
        )
        if not issue and not concrete_fix:
            continue
        defects.append(
            VisualDefect(
                severity=sev,
                dimension=dim,
                frame=matched_frame or raw_frame,
                region_bbox_norm=bbox,
                issue=issue,
                target_file_hint=target_hint,
                concrete_fix=concrete_fix,
                downgraded_from_p0_reason=downgrade_reason,
            )
        )

    p0_count = sum(1 for d in defects if d.severity == "P0_BLOCKER")
    p1_count = sum(1 for d in defects if d.severity == "P1_MAJOR")
    p2_count = sum(1 for d in defects if d.severity == "P2_ADVISORY")
    effective_verdict = "REWORK_REQUIRED" if p0_count > 0 else "PASS"

    summary = limits.clip_head_tail(
        str(obj.get("summary") or "").strip(),
        int(limits.VISUAL_VLM_SUMMARY_CHARS),
    )
    if not summary:
        if p0_count > 0:
            summary = f"多模态视觉评审检出 {p0_count} 项 P0 阻断缺陷。"
        elif p1_count > 0:
            summary = f"多模态视觉评审无 P0 阻断项（含 {p1_count} 项 P1 可选打磨建议、{p2_count} 项 P2 建议）。"
        else:
            summary = "多模态视觉评审通过（无 P0/P1 缺陷）。"

    screenshot_refs = [
        {
            "label": str(s.get("label") or ""),
            "state": str(s.get("state") or ""),
            "path": str(s.get("path") or ""),
            "width": int(s.get("width") or 0),
            "height": int(s.get("height") or 0),
        }
        for s in (screenshots or [])
        if isinstance(s, dict)
    ]

    return VisualReviewResult(
        schema_version=VISUAL_REVIEW_SCHEMA_VERSION,
        visual_vlm_status="REVIEWED",
        reviewer_model=str(reviewer_model or ""),
        verdict=effective_verdict,
        scores=scores,
        mean_score=mean_score,
        defects=defects,
        p0_count=p0_count,
        p1_count=p1_count,
        p2_count=p2_count,
        downgraded_p0_count=downgraded_p0_count,
        summary=summary,
        screenshots=screenshot_refs,
        human_spot_check_recommended=False,
        fallback_models_tried=list(fallback_models_tried or []),
    )


def _extract_prev_round_metrics(
    previous_rounds: Optional[Sequence[Any]],
) -> Tuple[Optional[int], Optional[float]]:
    if not previous_rounds:
        return None, None
    for raw in reversed(list(previous_rounds)):
        data = _as_dict(raw)
        if not data:
            continue
        status = str(data.get("visual_vlm_status") or "").strip().upper()
        if status and status != "REVIEWED":
            continue
        p0 = data.get("p0_count")
        if p0 is None and isinstance(data.get("defects"), list):
            p0 = sum(
                1
                for d in data["defects"]
                if isinstance(d, dict) and _normalize_severity(d.get("severity")) == "P0_BLOCKER"
            )
        mean = data.get("mean_score")
        if mean is None and isinstance(data.get("scores"), dict):
            vals = []
            for v in data["scores"].values():
                if not isinstance(v, bool):
                    try:
                        f = float(v)
                        if math.isfinite(f):
                            vals.append(f)
                    except (TypeError, ValueError):
                        pass
            if vals:
                mean = sum(vals) / float(len(vals))
        try:
            prev_p0 = int(p0) if p0 is not None else None
        except (TypeError, ValueError):
            prev_p0 = None
        try:
            prev_mean = float(mean) if mean is not None else None
        except (TypeError, ValueError):
            prev_mean = None
        if prev_p0 is not None or prev_mean is not None:
            return prev_p0, prev_mean
    return None, None


def _build_rework_guidance(defects: Sequence[VisualDefect], *, include_p1: bool) -> List[Dict[str, Any]]:
    allowed = {"P0_BLOCKER", "P1_MAJOR"} if include_p1 else {"P0_BLOCKER"}
    guidance: List[Dict[str, Any]] = []
    for d in defects:
        if d.severity not in allowed:
            continue
        guidance.append(
            {
                "severity": d.severity,
                "dimension": d.dimension,
                "frame": d.frame,
                "region_bbox_norm": d.region_bbox_norm,
                "issue": d.issue,
                "target_file_hint": d.target_file_hint,
                "concrete_fix": d.concrete_fix,
            }
        )
    return guidance


def evaluate_visual_review_gate(
    review_result: Any,
    *,
    visual_round: int = 0,
    previous_rounds: Optional[Sequence[Any]] = None,
    l1_passed: bool = True,
    max_polish_rounds: Optional[int] = None,
    block_on_first_round_p1: bool = False,
) -> VisualGateDecision:
    """Apply the 5 anti-loop guardrails to a ``VisualReviewResult``."""
    raw_cap = (
        limits.VISUAL_VLM_MAX_POLISH_ROUNDS
        if max_polish_rounds is None
        else int(max_polish_rounds)
    )
    bounded_max = max(0, min(int(limits.VISUAL_VLM_HARD_MAX_ROUNDS), raw_cap))
    cur_round = max(0, int(visual_round or 0))

    if isinstance(review_result, VisualReviewResult):
        res = review_result
    else:
        res = VisualReviewResult.model_validate(_as_dict(review_result))

    prev_p0, prev_mean = _extract_prev_round_metrics(previous_rounds)
    score_gain: Optional[float] = None
    if res.mean_score is not None and prev_mean is not None:
        score_gain = round(float(res.mean_score) - float(prev_mean), 4)

    base_kwargs: Dict[str, Any] = {
        "visual_round": cur_round,
        "max_polish_rounds": bounded_max,
        "p0_count": int(res.p0_count),
        "p1_count": int(res.p1_count),
        "p2_count": int(res.p2_count),
        "downgraded_p0_count": int(res.downgraded_p0_count),
        "mean_score": res.mean_score,
        "previous_p0_count": prev_p0,
        "previous_mean_score": prev_mean,
        "score_gain": score_gain,
    }

    if not l1_passed:
        return VisualGateDecision(
            action="rework",
            blocking=True,
            disposition_required=False,
            reason="visual_l1_failed",
            rework_guidance=[],
            **base_kwargs,
        )

    # 护栏 5：非视觉模型/传输失败 → NO_VERDICT，不假绿不死循环
    if res.visual_vlm_status in ("NO_VERDICT_UNAVAILABLE", "NO_VERDICT_TRANSPORT"):
        return VisualGateDecision(
            action="no_verdict",
            blocking=False,
            disposition_required=False,
            reason="visual_vlm_unavailable_fallback_l1",
            rework_guidance=[],
            **base_kwargs,
        )
    if res.visual_vlm_status != "REVIEWED":
        return VisualGateDecision(
            action="pass",
            blocking=False,
            disposition_required=False,
            reason=f"visual_vlm_{res.visual_vlm_status.lower()}",
            rework_guidance=[],
            **base_kwargs,
        )

    # 护栏 1–4：P0 阻断 + 单调收敛熔断 + 预算上限转人工裁决
    if res.p0_count > 0:
        guidance = _build_rework_guidance(res.defects, include_p1=True)
        min_gain = float(limits.VISUAL_VLM_MIN_SCORE_GAIN_MILLIS) / 1000.0
        if cur_round >= 1 and prev_p0 is not None:
            p0_not_reduced = int(res.p0_count) >= int(prev_p0)
            gain_too_small = score_gain is None or score_gain < min_gain
            if p0_not_reduced and gain_too_small:
                return VisualGateDecision(
                    action="human_disposition",
                    blocking=True,
                    disposition_required=True,
                    reason="visual_non_converging",
                    rework_guidance=guidance,
                    **base_kwargs,
                )
        if cur_round >= bounded_max:
            return VisualGateDecision(
                action="human_disposition",
                blocking=True,
                disposition_required=True,
                reason="visual_polish_budget_exhausted",
                rework_guidance=guidance,
                **base_kwargs,
            )
        return VisualGateDecision(
            action="rework",
            blocking=True,
            disposition_required=False,
            reason="visual_vlm_p0_blocker",
            rework_guidance=guidance,
            **base_kwargs,
        )

    # P0 == 0 且存在 P1：仅首轮有预算余额时标记 optional_polish；达上限或次轮直接放行
    if res.p1_count > 0:
        if cur_round == 0 and bounded_max > 0:
            return VisualGateDecision(
                action="optional_polish",
                blocking=bool(block_on_first_round_p1),
                disposition_required=False,
                reason="visual_vlm_p1_optional_polish",
                rework_guidance=_build_rework_guidance(res.defects, include_p1=True),
                **base_kwargs,
            )
        return VisualGateDecision(
            action="pass",
            blocking=False,
            disposition_required=False,
            reason="visual_vlm_p0_clear_p1_advisory",
            rework_guidance=[],
            **base_kwargs,
        )

    # 仅 P2 或零缺陷：永不阻断、永不返工
    return VisualGateDecision(
        action="pass",
        blocking=False,
        disposition_required=False,
        reason="visual_vlm_passed",
        rework_guidance=[],
        **base_kwargs,
    )


__all__ = [
    "VISUAL_DEFECT_SEVERITIES",
    "VISUAL_REVIEW_SCHEMA_VERSION",
    "VISUAL_RUBRIC_DIMENSIONS",
    "VisualDefect",
    "VisualGateDecision",
    "VisualReviewResult",
    "build_visual_review_messages",
    "evaluate_visual_review_gate",
    "normalize_image_attachment_to_block",
    "parse_visual_review_response",
    "prepare_visual_frame_attachments",
]

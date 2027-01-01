from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import sys
import uuid
from html import escape as xml_escape
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field

from app.config import Settings
from app.db import Database, utc_now_iso
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.l1 import (
    AuditIssue,
    AuditReport,
    ConflictItem,
    ControlledRevisionRecord,
    CopywritingPack,
    DetailDesignPack,
    DisciplineRestatement,
    ExperienceBeat,
    FrozenPlanBundle,
    FusionPairVerdict,
    HardConstraints,
    HighlightAnchor,
    IdeationCard,
    IdeationMode,
    L1ApplyRevisionRequest,
    L1AuditRepairRequest,
    L1BoundaryRequest,
    L1DealRequest,
    L1FreezeRequest,
    L1FuseRequest,
    L1LockPillarRequest,
    L1NoteCreateRequest,
    L1ResolveReviewRequest,
    L1State,
    L1TrayUpdateRequest,
    L1UnlockPillarRequest,
    NoteScope,
    PillarName,
    PillarSelection,
    RequirementItem,
    ReviewTicket,
    SkeletonDraft,
    SkeletonModule,
    UserNote,
    WhiteboardSvg,
)
from app.services.l1_angles import pick_angles_for_roll
from app.services.locks import LockManager
from app.services.projects import ProjectService

T = TypeVar("T", bound=BaseModel)

ALL_PILLARS: tuple[PillarName, ...] = ("gameplay", "narrative", "art", "audio")

PILLAR_LABELS: dict[str, str] = {
    "gameplay": "核心玩法",
    "narrative": "叙事与世界",
    "art": "视觉美术",
    "audio": "声音与节奏",
}

SEAT_LABELS: dict[str, str] = {
    "player_experience": "玩家体验席",
    "narrative": "叙事体验席",
    "engineering_feasibility": "程序可行性席",
    "art_scope": "美术控量席",
}

ENGINE_BLACKLIST_TERMS: tuple[str, ...] = (
    "gdscript",
    "node2d",
    "characterbody2d",
    "requestanimationframe",
    "canvasRenderingContext2d",
    "index.html",
    ".gd",
    ".tscn",
    "project.godot",
    "getelementbyid",
    "addEventListener",
    "unity",
    "unreal",
    "blueprint",
    "prefab",
)

_ENGINE_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"canvasRenderingContext2d", re.IGNORECASE), "画面绘制能力"),
    (re.compile(r"requestanimationframe", re.IGNORECASE), "实时帧推进机制"),
    (re.compile(r"characterbody2d", re.IGNORECASE), "可移动角色对象"),
    (re.compile(r"getelementbyid", re.IGNORECASE), "界面元素引用"),
    (re.compile(r"addEventListener", re.IGNORECASE), "交互事件响应"),
    (re.compile(r"project\.godot", re.IGNORECASE), "工程配置文件"),
    (re.compile(r"index\.html", re.IGNORECASE), "游戏启动入口"),
    (re.compile(r"\bgdscript\b", re.IGNORECASE), "游戏逻辑规则"),
    (re.compile(r"\bnode2d\b", re.IGNORECASE), "场景节点对象"),
    (re.compile(r"\bblueprint\b", re.IGNORECASE), "可视化逻辑规则"),
    (re.compile(r"\bprefab\b", re.IGNORECASE), "可复用实体模板"),
    (re.compile(r"\bunreal\b", re.IGNORECASE), "运行载体"),
    (re.compile(r"\bunity\b", re.IGNORECASE), "运行载体"),
    (re.compile(r"[A-Za-z0-9_\-/]+\.tscn(?![A-Za-z0-9_])", re.IGNORECASE), "场景定义"),
    (re.compile(r"[A-Za-z0-9_\-/]+\.gd(?![A-Za-z0-9_])", re.IGNORECASE), "逻辑定义"),
    (re.compile(r"\.tscn(?![A-Za-z0-9_])", re.IGNORECASE), "场景定义"),
    (re.compile(r"\.gd(?![A-Za-z0-9_])", re.IGNORECASE), "逻辑定义"),
]

_ENGINE_DETECT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (term, re.compile(re.escape(term) + r"(?![A-Za-z0-9_])", re.IGNORECASE))
    if term.startswith(".")
    else (term, re.compile(re.escape(term), re.IGNORECASE))
    for term in ENGINE_BLACKLIST_TERMS
]

_PLACEHOLDER_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("TODO", re.compile(r"\bTODO\b", re.IGNORECASE)),
    ("TBD", re.compile(r"\bTBD\b", re.IGNORECASE)),
    ("待定", re.compile(r"待定")),
    ("占位", re.compile(r"占位")),
    ("???", re.compile(r"\?\?\?")),
]

_PLACEHOLDER_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bTODO\b", re.IGNORECASE), "按策划定案落实"),
    (re.compile(r"\bTBD\b", re.IGNORECASE), "按策划定案落实"),
    (re.compile(r"待定"), "已明确"),
    (re.compile(r"占位"), "正式内容"),
    (re.compile(r"\?\?\?"), "待确认细节已收敛"),
]

_SEAT_ORDER: tuple[Literal["player_experience", "narrative", "engineering_feasibility", "art_scope"], ...] = (
    "player_experience",
    "narrative",
    "engineering_feasibility",
    "art_scope",
)


# --- Pure Deterministic Module-Level Helpers ---


def compute_canonical_sha256(snapshot_dir: Path) -> str:
    """Compute canonical SHA-256 across all files under snapshot_dir except manifest.json.

    Sorted by POSIX relative path, strips UTF-8 BOM, normalizes CRLF/CR to LF.
    """
    hasher = hashlib.sha256()
    entries: list[tuple[str, Path]] = []
    for path in snapshot_dir.rglob("*"):
        if not path.is_file():
            continue
        rel_posix = path.relative_to(snapshot_dir).as_posix()
        if rel_posix == "manifest.json":
            continue
        entries.append((rel_posix, path))
    entries.sort(key=lambda item: item[0])
    for rel_posix, path in entries:
        raw = path.read_bytes()
        hasher.update(rel_posix.encode("utf-8"))
        hasher.update(b"\0")
        try:
            text = raw.decode("utf-8")
            if text.startswith("\ufeff"):
                text = text[1:]
            normalized = text.replace("\r\n", "\n").replace("\r", "\n")
            hasher.update(normalized.encode("utf-8"))
        except UnicodeDecodeError:
            hasher.update(raw)
        hasher.update(b"\0")
    return hasher.hexdigest()


def _find_engine_terms(text: str) -> list[str]:
    if not text:
        return []
    hits: list[str] = []
    for term, pattern in _ENGINE_DETECT_PATTERNS:
        if pattern.search(text):
            hits.append(term)
    return hits


def _clean_engine_terms(text: str) -> str:
    if not text:
        return text
    out = text
    for pattern, repl in _ENGINE_REPLACEMENTS:
        out = pattern.sub(repl, out)
    return out


def _find_placeholders(text: str) -> list[str]:
    if not text:
        return []
    hits: list[str] = []
    for label, pattern in _PLACEHOLDER_PATTERNS:
        if pattern.search(text):
            hits.append(label)
    return hits


def _clean_placeholders(text: str) -> str:
    if not text:
        return text
    out = text
    for pattern, repl in _PLACEHOLDER_REPLACEMENTS:
        out = pattern.sub(repl, out)
    return out


def _clean_text(text: str) -> str:
    return _clean_placeholders(_clean_engine_terms(text))


def _bump_minor_version(version: str) -> str:
    clean = version.lstrip("vV").strip()
    parts = clean.split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        major, minor, _patch = int(parts[0]), int(parts[1]), int(parts[2])
        return f"{major}.{minor + 1}.0"
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return f"{int(parts[0])}.{int(parts[1]) + 1}.0"
    return "1.1.0"


def _parse_version_tuple(version: str) -> tuple[int, int, int]:
    clean = version.lstrip("vV").strip()
    parts = clean.split(".")
    nums: list[int] = []
    for p in parts[:3]:
        nums.append(int(p) if p.isdigit() else 0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def _short_text(text: str, max_len: int = 36) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


# --- Structured LLM Response Schemas ---


class _BoundaryLLMOutput(BaseModel):
    mode: IdeationMode = "diverge"
    session_duration: str = "3-5 分钟"
    art_style_lock: str = ""
    reference_works: list[str] = Field(default_factory=list)
    taboos: list[str] = Field(default_factory=list)
    summary: str = ""


class _CardLLMItem(BaseModel):
    title: str
    concrete_action: str
    tradeoff_cost: str
    contrast_hook: str
    tier: Literal["green", "yellow", "red"] = "green"
    downscale_fix: str = ""


class _DealCardsLLMOutput(BaseModel):
    cards: list[_CardLLMItem] = Field(default_factory=list)


class _FusionLLMOutput(BaseModel):
    pairs: list[FusionPairVerdict] = Field(default_factory=list)
    fusion_summary: str = ""


class _SkeletonLLMOutput(BaseModel):
    pitch_10s: str
    experience_beats: list[ExperienceBeat] = Field(default_factory=list)
    modules: list[SkeletonModule] = Field(default_factory=list)
    highlight_anchors: list[HighlightAnchor] = Field(default_factory=list)
    design_decisions: list[str] = Field(default_factory=list)


class _SeatTicketRaw(BaseModel):
    severity: Literal["blocker", "major", "minor"] = "major"
    target_module_id: str = ""
    issue: str
    suggestion: str
    is_cross_conflict: bool = False
    conflict_title: str = ""
    conflict_with_seat: str = ""
    left_position: str = ""
    right_position: str = ""
    ai_compromise: str = ""
    pillar_rule_proposal: str = ""


class _SeatReviewLLMOutput(BaseModel):
    tickets: list[_SeatTicketRaw] = Field(default_factory=list)


_COPY_KEY_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")


class _SystemDetailLLMOutput(BaseModel):
    system_requirements: list[RequirementItem] = Field(default_factory=list)
    system_restatement: DisciplineRestatement
    numeric_constants: list[dict[str, Any]] = Field(default_factory=list)


class _SceneDetailLLMOutput(BaseModel):
    scene_requirements: list[RequirementItem] = Field(default_factory=list)
    art_requirements: list[RequirementItem] = Field(default_factory=list)
    audio_requirements: list[RequirementItem] = Field(default_factory=list)
    art_restatement: DisciplineRestatement
    audio_restatement: DisciplineRestatement
    golden_sparks: list[dict[str, str]] = Field(default_factory=list)


class _CopywritingLLMOutput(BaseModel):
    copywriting: CopywritingPack = Field(default_factory=CopywritingPack)
    narrative_restatement: DisciplineRestatement


class _AuditIssueRaw(BaseModel):
    severity: Literal["blocker", "warning"] = "warning"
    node_ref: str = "experience"
    message: str
    suggestion: str


class _ExperienceAuditLLMOutput(BaseModel):
    experience_summary: str
    issues: list[_AuditIssueRaw] = Field(default_factory=list)


class _IssueRequirementPatch(BaseModel):
    req_id: str
    module_id: str | None = None
    title: str | None = None
    description: str | None = None
    acceptance_criteria: str | None = None
    asset_ids: list[str] | None = None


class _IssueFixLLMOutput(BaseModel):
    summary: str = ""
    skeleton: SkeletonDraft | None = None
    narration_briefing: str | None = None
    ui_hints: list[dict[str, str]] | None = None
    restatements: list[DisciplineRestatement] | None = None
    interaction_copy: list[dict[str, Any]] | None = None
    numeric_constants: list[dict[str, Any]] | None = None
    requirement_updates: list[_IssueRequirementPatch] = Field(default_factory=list)
    requirement_additions: list[RequirementItem] = Field(default_factory=list)


class _RevisionRequirementPatch(BaseModel):
    """Controlled-revision patch: only req_id + the three allowed mutable fields.

    ``extra="allow"`` is deliberate: out-of-scope keys returned by a model are
    captured (instead of silently dropped/coerced) and then rejected
    programmatically by ``apply_controlled_revision`` (REV-02).
    """

    model_config = {"extra": "allow"}

    req_id: str
    title: str | None = None
    description: str | None = None
    acceptance_criteria: str | None = None


class _RevisionLLMOutput(BaseModel):
    updated_requirements: list[_RevisionRequirementPatch] = Field(default_factory=list)
    revision_decision_note: str = ""


# REV-02 structural-intent guard.  A controlled revision may only rewrite the
# title/description/acceptance_criteria of accepted requirements; any human
# request that needs new/deleted requirements, module changes, asset ownership
# changes, req-id changes or slicing changes must be rejected with
# "需要重新规划" instead of being silently applied.
_REVISION_STRUCTURAL_INTENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "新增或删除需求",
        re.compile(r"(新增|增加|添加|追加|扩充|删除|移除|去掉|砍掉|取消).{0,10}(需求|需求项|子需求)"),
    ),
    (
        "新增、删除或调整模块",
        re.compile(
            r"(新增|增加|添加|删除|移除|合并|拆分|重命名|调整|修改|变更|重组).{0,6}模块|模块结构"
            r"|模块.{0,10}(迁移|移到|移入|改到|换到|换为|改为|并入|合并|拆分)"
        ),
    ),
    (
        "修改需求编号",
        re.compile(
            r"(修改|变更|更改|调整|改|换|迁移|移动|切换|转移).{0,14}(需求编号|req_id|编号)"
            r"|(需求编号|req_id|编号).{0,10}(改为|改成|变更|修改|调整|改到|换|删|新增)"
        ),
    ),
    (
        "修改所属模块",
        re.compile(
            r"(修改|变更|更改|调整|改|换|迁移|移动|切换|转移|挂).{0,14}(所属模块|模块归属|module_id|挂到|移到)"
            r"|(所属模块|模块归属|module_id).{0,10}(改为|改成|变更|修改|调整|改到|换|移|挂)"
        ),
    ),
    (
        "修改资产归属",
        re.compile(
            r"(修改|变更|更改|调整|改|换|迁移|转移|划归|归).{0,14}(资产归属|所属资产|资产编号|asset_ids)"
            r"|(资产归属|所属资产|资产编号|asset_ids).{0,10}(改为|改成|变更|修改|调整|改到|换|移|划归)"
        ),
    ),
    (
        "调整切片划分",
        re.compile(r"切片划分|切片方式|任务图|重新规划|重新切片|重新划分|(拆分|合并|重排|调整|修改|变更|重做).{0,4}切片"),
    ),
    (
        "改写结构对象",
        re.compile(
            r"(把|将).{0,24}(模块|编号|资产|切片).{0,10}(改|换|删|移|迁|调整|拆分|合并)"
            r"|(把|将).{0,30}(移到|迁到|换到|挂到|改到).{0,8}(模块|切片|资产)"
        ),
    ),
)

_REVISION_NEGATIONS: tuple[str, ...] = (
    "不得",
    "不要",
    "不可",
    "不能",
    "无需",
    "不需要",
    "禁止",
    "不准",
    "勿",
    "别",
    "保持",
    "保留",
    "不变",
)


def _revision_structural_intent(raw_requirement: str) -> str:
    text = raw_requirement or ""
    for label, pattern in _REVISION_STRUCTURAL_INTENT_PATTERNS:
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 8) : match.start()]
            suffix = text[match.end() : match.end() + 6]
            if any(neg in prefix for neg in _REVISION_NEGATIONS):
                continue
            if "不变" in suffix or "不改" in suffix:
                continue
            return label
    return ""


# --- SVG Whiteboard Generator (Pure Deterministic) ---


def _build_whiteboards(
    *,
    project_name: str,
    idea_text: str,
    constraints: HardConstraints,
    skeleton: SkeletonDraft | None = None,
) -> list[WhiteboardSvg]:
    now = utc_now_iso()
    name_esc = xml_escape(_short_text(project_name, 18))
    idea_esc = xml_escape(_short_text(idea_text, 30))
    duration_esc = xml_escape(_short_text(constraints.session_duration or "3-5 分钟", 16))
    style_esc = xml_escape(_short_text(constraints.art_style_lock or "风格化矢量 2D", 20))
    mode_label = "按原设细化" if constraints.mode == "refine" else "多角度发散"

    modules = skeleton.modules if skeleton and skeleton.modules else []
    beats = skeleton.experience_beats if skeleton and skeleton.experience_beats else []

    # 1. Concept Structure Board
    mod_nodes_svg: list[str] = []
    if modules:
        step = max(120, min(145, 560 // max(1, len(modules))))
        for idx, mod in enumerate(modules[:4]):
            x = 40 + idx * step
            w = step - 18
            title_esc = xml_escape(_short_text(mod.name, 9))
            sum_esc = xml_escape(_short_text(mod.summary, 11))
            mod_nodes_svg.append(
                f'<rect x="{x}" y="190" width="{w}" height="92" rx="10" fill="#232220" stroke="#c8a96e" stroke-width="1.5"/>'
                f'<text x="{x + w / 2:.0f}" y="220" text-anchor="middle" fill="#e9dfc8" font-size="13" font-weight="600">{title_esc}</text>'
                f'<text x="{x + w / 2:.0f}" y="246" text-anchor="middle" fill="#a9a295" font-size="10">{sum_esc}</text>'
                f'<line x1="320" y1="146" x2="{x + w / 2:.0f}" y2="190" stroke="#8a7a56" stroke-width="1.4" stroke-dasharray="4 3"/>'
            )
    else:
        for idx, p in enumerate(constraints.pillar_order[:4]):
            x = 40 + idx * 142
            p_label = xml_escape(PILLAR_LABELS.get(p, p))
            mod_nodes_svg.append(
                f'<rect x="{x}" y="190" width="126" height="88" rx="10" fill="#232220" stroke="#6f6655" stroke-width="1.4"/>'
                f'<text x="{x + 63}" y="226" text-anchor="middle" fill="#e9dfc8" font-size="13" font-weight="600">支柱 {idx + 1}</text>'
                f'<text x="{x + 63}" y="250" text-anchor="middle" fill="#c8a96e" font-size="12">{p_label}</text>'
                f'<line x1="320" y1="146" x2="{x + 63}" y2="190" stroke="#8a7a56" stroke-width="1.4" stroke-dasharray="4 3"/>'
            )

    concept_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">'
        '<defs><radialGradient id="bgC" cx="50%" cy="35%" r="75%">'
        '<stop offset="0%" stop-color="#2a2723"/><stop offset="100%" stop-color="#171614"/>'
        '</radialGradient></defs>'
        '<rect x="0" y="0" width="640" height="360" rx="12" fill="url(#bgC)"/>'
        f'<text x="28" y="34" fill="#c8a96e" font-size="15" font-weight="700">概念结构板 · {name_esc}</text>'
        f'<text x="612" y="34" text-anchor="end" fill="#a9a295" font-size="11">{xml_escape(mode_label)} · {duration_esc}</text>'
        '<rect x="130" y="64" width="380" height="82" rx="12" fill="#2c2822" stroke="#c8a96e" stroke-width="2"/>'
        f'<text x="320" y="96" text-anchor="middle" fill="#f3ebd8" font-size="15" font-weight="700">{name_esc}</text>'
        f'<text x="320" y="122" text-anchor="middle" fill="#bfb7a7" font-size="11">{idea_esc}</text>'
        + "".join(mod_nodes_svg)
        + f'<rect x="40" y="302" width="560" height="34" rx="8" fill="#1e1d1b" stroke="#3f3b34" stroke-width="1"/>'
        f'<text x="320" y="324" text-anchor="middle" fill="#b7af9e" font-size="11">画风锁定：{style_esc}  |  时间预算：{constraints.time_budget_minutes:.0f} 分钟</text>'
        '</svg>'
    )

    # 2. HUD Wireframe
    hud_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">'
        '<rect x="0" y="0" width="640" height="360" rx="12" fill="#181715"/>'
        f'<text x="28" y="30" fill="#c8a96e" font-size="14" font-weight="700">HUD 布局线框图 · {name_esc}</text>'
        '<rect x="28" y="46" width="584" height="286" rx="10" fill="#21201d" stroke="#5b5447" stroke-width="1.6"/>'
        '<rect x="44" y="60" width="160" height="34" rx="6" fill="#2c2924" stroke="#c8a96e" stroke-width="1.2"/>'
        '<text x="124" y="82" text-anchor="middle" fill="#e9dfc8" font-size="11">生命 / 资源状态槽</text>'
        '<rect x="224" y="60" width="192" height="34" rx="6" fill="#2c2924" stroke="#7d7462" stroke-width="1.2"/>'
        f'<text x="320" y="82" text-anchor="middle" fill="#d8d0c0" font-size="11">目标进度 · {duration_esc}</text>'
        '<rect x="436" y="60" width="160" height="34" rx="6" fill="#2c2924" stroke="#7d7462" stroke-width="1.2"/>'
        '<text x="516" y="82" text-anchor="middle" fill="#d8d0c0" font-size="11">分数 / 节奏倍率</text>'
        '<rect x="64" y="112" width="512" height="150" rx="8" fill="#1a1917" stroke="#4f493e" stroke-dasharray="6 4" stroke-width="1.4"/>'
        '<circle cx="220" cy="188" r="24" fill="#3a3327" stroke="#c8a96e" stroke-width="2"/>'
        '<text x="220" y="192" text-anchor="middle" fill="#f3ebd8" font-size="10">主角焦点</text>'
        '<polygon points="410,162 440,188 410,214 380,188" fill="#2b3330" stroke="#79a899" stroke-width="1.8"/>'
        '<text x="410" y="192" text-anchor="middle" fill="#cce0d8" font-size="10">互动目标</text>'
        '<line x1="248" y1="188" x2="374" y2="188" stroke="#c8a96e" stroke-width="1.6" stroke-dasharray="5 3"/>'
        '<text x="311" y="178" text-anchor="middle" fill="#c8a96e" font-size="10">核心操作与反馈</text>'
        '<rect x="44" y="276" width="380" height="40" rx="6" fill="#2a2722" stroke="#6f6655" stroke-width="1.2"/>'
        '<text x="234" y="301" text-anchor="middle" fill="#cfc7b7" font-size="11">关键操作提示与短对白区</text>'
        '<rect x="442" y="276" width="154" height="40" rx="6" fill="#2d2922" stroke="#c8a96e" stroke-width="1.2"/>'
        '<text x="519" y="301" text-anchor="middle" fill="#e9dfc8" font-size="11">快捷技能 / 重开</text>'
        '</svg>'
    )

    # 3. Level Flow Diagram
    default_beats = [
        ("拍 1 · 开局3秒", "直入目标", "#79a899"),
        ("拍 2 · 核心循环", "操作与反馈", "#c8a96e"),
        ("拍 3 · 风险抉择", "爽点升级", "#d4846a"),
        ("拍 4 · 结算重开", "复盘激励", "#8ca0c8"),
    ]
    beat_svg_parts: list[str] = []
    for idx in range(4):
        if idx < len(beats):
            b_title = xml_escape(_short_text(beats[idx].stage_label, 10))
            b_sub = xml_escape(_short_text(beats[idx].emotion_goal, 10))
            accent = default_beats[idx][2]
        else:
            b_title, b_sub, accent = default_beats[idx]
        x = 34 + idx * 148
        beat_svg_parts.append(
            f'<rect x="{x}" y="118" width="124" height="122" rx="10" fill="#23221f" stroke="{accent}" stroke-width="1.8"/>'
            f'<circle cx="{x + 62}" cy="148" r="14" fill="{accent}" fill-opacity="0.22" stroke="{accent}" stroke-width="1.4"/>'
            f'<text x="{x + 62}" y="152" text-anchor="middle" fill="#f3ebd8" font-size="11" font-weight="700">{idx + 1}</text>'
            f'<text x="{x + 62}" y="186" text-anchor="middle" fill="#ece4d2" font-size="12" font-weight="600">{b_title}</text>'
            f'<text x="{x + 62}" y="212" text-anchor="middle" fill="#a9a295" font-size="10">{b_sub}</text>'
        )
        if idx < 3:
            beat_svg_parts.append(
                f'<line x1="{x + 124}" y1="179" x2="{x + 148}" y2="179" stroke="#c8a96e" stroke-width="2"/>'
                f'<polygon points="{x + 148},179 {x + 140},174 {x + 140},184" fill="#c8a96e"/>'
            )

    flow_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">'
        '<rect x="0" y="0" width="640" height="360" rx="12" fill="#181715"/>'
        f'<text x="28" y="34" fill="#c8a96e" font-size="15" font-weight="700">单局关卡动线图 · {name_esc}</text>'
        f'<text x="612" y="34" text-anchor="end" fill="#a9a295" font-size="11">目标时长：{duration_esc}</text>'
        + "".join(beat_svg_parts)
        + '<path d="M 540 240 C 540 304, 96 304, 96 244" fill="none" stroke="#8a7a56" stroke-width="1.6" stroke-dasharray="6 4"/>'
        '<polygon points="96,240 91,250 101,250" fill="#8a7a56"/>'
        '<text x="320" y="316" text-anchor="middle" fill="#b7af9e" font-size="11">再开一局回流动线（保留节奏感与进阶目标）</text>'
        '</svg>'
    )

    return [
        WhiteboardSvg(
            board_id="wb_concept",
            kind="concept_board",
            title="概念结构板",
            svg_markup=concept_svg,
            updated_at=now,
        ),
        WhiteboardSvg(
            board_id="wb_hud",
            kind="hud_wireframe",
            title="HUD 布局线框图",
            svg_markup=hud_svg,
            updated_at=now,
        ),
        WhiteboardSvg(
            board_id="wb_flow",
            kind="level_flow",
            title="单局关卡动线图",
            svg_markup=flow_svg,
            updated_at=now,
        ),
    ]


class L1Engine:
    """L1 Planning Engine (Step 0-5) — strictly specifies WHAT, never engine HOW."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        event_bus: EventBus,
        locks: LockManager,
        projects: ProjectService,
        llm_client: Any,  # backend.app.llm.client.LLMClient
    ) -> None:
        self.settings = settings
        self.db = db
        self.event_bus = event_bus
        self.locks = locks
        self.projects = projects
        self.llm_client = llm_client
        self._last_producer_families: dict[str, set[str]] = {}
        self._last_producer_model_ids: dict[str, set[str]] = {}
        # (project_id, pillar) -> (raw_cards, used_angles)
        self._prefetch_cache: dict[tuple[str, str], tuple[list[IdeationCard], list[str]]] = {}
        self._prefetch_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}

    # --- State & Helpers ---

    def get_state(self, project_id: str) -> L1State:
        _row, l1, _l2, _l3 = self.projects.load_all(project_id)
        self._ensure_pillars(l1)
        for p, sel in l1.pillars.items():
            sel.prefetch_ready = (project_id, p) in self._prefetch_cache
        return l1

    def _ensure_pillars(self, l1: L1State) -> None:
        order = self._normalize_pillar_order(l1.hard_constraints.pillar_order)
        l1.hard_constraints.pillar_order = order
        for p in ALL_PILLARS:
            if p not in l1.pillars:
                l1.pillars[p] = PillarSelection(pillar=p)

    @staticmethod
    def _normalize_pillar_order(raw_order: list[PillarName]) -> list[PillarName]:
        """Preserve user's chosen 1-4 focus pillars without forcing all 4.
        Remaining unselected pillars are auto-derived in Step 2 or optionally added via +顺延加选.
        """
        result: list[PillarName] = []
        for p in raw_order:
            if p in ALL_PILLARS and p not in result:
                result.append(p)
        if not result:
            return ["gameplay", "narrative"]
        return result

    def _clear_prefetch(self, project_id: str, pillar: str | None = None) -> None:
        keys = [
            k
            for k in list(self._prefetch_cache.keys()) + list(self._prefetch_tasks.keys())
            if k[0] == project_id and (pillar is None or k[1] == pillar)
        ]
        for k in set(keys):
            self._prefetch_cache.pop(k, None)
            task = self._prefetch_tasks.pop(k, None)
            if task is not None and not task.done():
                task.cancel()

    def _format_upstream_context(self, l1: L1State, current_pillar: PillarName) -> tuple[str, list[str]]:
        """Collect all previously locked pillars' cards & fusion summaries so downstream
        card dealing & fusion strictly inherit and build upon earlier user choices.
        """
        lines: list[str] = []
        titles: list[str] = []
        for p in l1.hard_constraints.pillar_order:
            if p == current_pillar:
                break
            sel = l1.pillars.get(p)
            if not sel or not sel.locked or sel.skipped:
                continue
            cmap = {c.card_id: c for c in sel.dealt_cards}
            picked = [cmap[cid] for cid in sel.locked_card_ids if cid in cmap]
            if not picked:
                continue
            primary_id = sel.primary_card_id or picked[0].card_id
            card_bits: list[str] = []
            for c in picked:
                role = "【主卡】" if c.card_id == primary_id else "【辅卡】"
                titles.append(c.title)
                card_bits.append(
                    f"{role}《{c.title}》（动作：{c.concrete_action}；代价：{c.tradeoff_cost}；钩子：{c.contrast_hook}）"
                )
            fusion_bit = f"｜融合定调：{sel.fusion_summary}" if sel.fusion_summary else ""
            lines.append(f"- 已锁「{PILLAR_LABELS[p]}」：{' + '.join(card_bits)}{fusion_bit}")
        return ("\n".join(lines) if lines else "（当前为首个重点维度，尚无前置锁定定调）"), titles

    @staticmethod
    def _peek_open_notes(l1: L1State, scopes: set[NoteScope]) -> list[UserNote]:
        return [n for n in l1.notes if n.status == "open" and n.scope in scopes]

    @staticmethod
    def _consume_open_notes(l1: L1State, scopes: set[NoteScope]) -> list[UserNote]:
        now = utc_now_iso()
        consumed: list[UserNote] = []
        for note in l1.notes:
            if note.status == "open" and note.scope in scopes:
                note.status = "applied"
                note.applied_at = now
                consumed.append(note)
        return consumed

    @staticmethod
    def _format_notes_prompt(notes: list[UserNote]) -> str:
        if not notes:
            return "（无未落实用户注记）"
        return "\n".join(f"- [{n.scope}] {n.content}" for n in notes)

    async def _invoke_llm(
        self,
        *,
        project_id: str,
        slot: str,
        schema: type[T],
        system_prompt: str,
        user_prompt: str,
        avoid_families: list[str] | None = None,
        avoid_model_ids: list[str] | None = None,
        temperature: float = 0.4,
    ) -> tuple[T, dict[str, Any]]:
        try:
            result, meta = await self.llm_client.invoke_structured(
                slot,
                schema,
                system_prompt,
                user_prompt,
                project_id=project_id,
                avoid_model_ids=avoid_model_ids,
                temperature=temperature,
            )
            self.projects.clear_model_failure_attention(project_id, slot=slot)
            if slot in ("architect", "creative_review", "system_code", "content_design"):
                self._note_producer_meta(project_id, meta)
            return result, meta or {}
        except WorkbenchError as err:
            self.projects.record_model_failure_attention(
                project_id,
                layer="l1",
                slot=slot,
                error=err,
            )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l1",
                kind="model_failure",
                actor=f"L1·{slot}",
                title=err.envelope.title,
                message=err.envelope.meaning,
                payload={"slot": slot, "error_code": err.envelope.code},
            )
            raise

    def _note_producer_meta(
        self, project_id: str, meta: dict[str, Any] | None
    ) -> None:
        """Record every L1 authoring call's actual model ID so Step 4B
        independent QA avoids producer models (not families).

        The legacy family map is still populated for diagnostic consumers,
        but never participates in independence or routing decisions.
        """
        model_id = str((meta or {}).get("model_id") or "").strip()
        if model_id:
            self._last_producer_model_ids.setdefault(project_id, set()).add(model_id)
        fam = str(
            (meta or {}).get("family") or (meta or {}).get("provider") or ""
        ).strip()
        if fam:
            self._last_producer_families.setdefault(project_id, set()).add(fam)

    @staticmethod
    def _all_requirements(pack: DetailDesignPack) -> list[RequirementItem]:
        return (
            list(pack.system_requirements)
            + list(pack.scene_requirements)
            + list(pack.art_requirements)
            + list(pack.audio_requirements)
        )

    @staticmethod
    def _normalize_frozen_copy_and_constants(detail: DetailDesignPack) -> DetailDesignPack:
        """Normalize L1 frozen interaction-copy / numeric-constant tables.

        The copywriting table is authoritative; ui_hints ids are merged into
        it when missing so legacy/offline outputs still yield a frozen key
        registry for L2.
        """
        cw = detail.copywriting
        copy_items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in list(cw.interaction_copy or []):
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or item.get("id") or "").strip()
            text = str(item.get("text") or item.get("hint") or "").strip()
            if not key or not text or key in seen:
                continue
            seen.add(key)
            copy_items.append(
                {
                    "key": key,
                    "text": text,
                    "context": str(
                        item.get("context")
                        or item.get("trigger")
                        or item.get("note")
                        or ""
                    ).strip(),
                }
            )
        for hint in list(cw.ui_hints or []):
            if not isinstance(hint, dict):
                continue
            key = str(hint.get("key") or hint.get("id") or "").strip()
            text = str(hint.get("text") or hint.get("hint") or "").strip()
            if not key or not text or key in seen:
                continue
            seen.add(key)
            copy_items.append(
                {
                    "key": key,
                    "text": text,
                    "context": str(
                        hint.get("trigger")
                        or hint.get("location")
                        or hint.get("note")
                        or ""
                    ).strip(),
                }
            )
        cw.interaction_copy = copy_items
        constants: list[dict[str, Any]] = []
        const_seen: set[str] = set()
        for item in list(detail.numeric_constants or []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("key") or "").strip()
            raw_value = item.get("value")
            value = "" if raw_value is None else str(raw_value).strip()
            if not name or not value or name in const_seen:
                continue
            const_seen.add(name)
            constants.append(
                {
                    "name": name,
                    "value": value,
                    "unit": str(item.get("unit") or "").strip(),
                    "source": str(item.get("source") or "l1_freeze").strip(),
                }
            )
        detail.numeric_constants = constants
        return detail

    @staticmethod
    def _build_master_plan_markdown(
        *,
        project_name: str,
        idea_text: str,
        constraints: HardConstraints,
        skeleton: SkeletonDraft,
        detail: DetailDesignPack,
    ) -> str:
        lines: list[str] = [
            f"# 《{project_name}》核心总策划案",
            "",
            f"- **构思模式**：{'按原设细化' if constraints.mode == 'refine' else '多角度发散'}",
            f"- **单局时长**：{constraints.session_duration}",
            f"- **画风锁定**：{constraints.art_style_lock or '风格化 2D 矢量'}",
            f"- **时间预算**：{constraints.time_budget_minutes:.0f} 分钟",
            f"- **参考作品**：{'、'.join(constraints.reference_works) if constraints.reference_works else '无'}",
            f"- **明确禁忌**：{'、'.join(constraints.taboos) if constraints.taboos else '无'}",
            "",
            "## 1. 一句话灵感与 10 秒卖点",
            f"> {idea_text}",
            "",
            skeleton.pitch_10s,
            "",
            "## 2. 四拍横向体验流",
        ]
        for beat in skeleton.experience_beats:
            lines.append(
                f"{beat.beat_index}. **{beat.stage_label}**：玩家「{beat.player_action}」→ 反馈「{beat.system_feedback}」（情绪目标：{beat.emotion_goal}）"
            )
        lines.extend(["", "## 3. 核心模块清单"])
        for mod in skeleton.modules:
            deps = "、".join(mod.depends_on) if mod.depends_on else "无"
            lines.append(f"- `{mod.module_id}` **{mod.name}**：{mod.summary}（交互约定：{mod.interaction_contract}；前置：{deps}）")
        lines.extend(["", "## 4. 核心亮点人工检验锚点"])
        for anchor in skeleton.highlight_anchors:
            lines.append(
                f"- `{anchor.anchor_id}` [{anchor.kind}] **{anchor.title}**：{anchor.description}（检验要点：{anchor.player_check_hint}）"
            )

        for label, items in (
            ("5. 系统规则需求", detail.system_requirements),
            ("6. 场景节奏需求", detail.scene_requirements),
            ("7. 视觉美术需求", detail.art_requirements),
            ("8. 声音节奏需求", detail.audio_requirements),
        ):
            lines.extend(["", f"## {label}"])
            for req in items:
                assets = f"（逻辑资产：{', '.join(req.asset_ids)}）" if req.asset_ids else ""
                lines.append(
                    f"- `{req.req_id}` [{req.acceptance_strength}]（模块 `{req.module_id}`）**{req.title}**：{req.description} — 验收标准：{req.acceptance_criteria}{assets}"
                )

        lines.extend(["", "## 9. 文案与旁白简报", detail.copywriting.narration_briefing or "简洁明快的玩家引导。"])
        lines.extend(["", "## 10. 四工种理解复述"])
        for rest in detail.restatements:
            risks = "；".join(rest.key_risks) if rest.key_risks else "无"
            lines.append(f"- **{rest.label}**：{rest.understanding}（关注风险：{risks}）")

        if skeleton.design_decisions:
            lines.extend(["", "## 11. 关键设计裁决记录"])
            for decision in skeleton.design_decisions:
                lines.append(f"- {decision}")
        return "\n".join(lines) + "\n"

    # --- Step 0: Boundary & Whiteboards ---

    async def confirm_boundary(self, project_id: str, req: L1BoundaryRequest) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法重新修改 Step 0 定界。")

        pillar_order = self._normalize_pillar_order(req.pillar_order)
        mode = req.mode
        session_duration = req.session_duration
        art_style_lock = req.art_style_lock.strip()
        reference_works = [w.strip() for w in req.reference_works if w.strip()]
        taboos = [t.strip() for t in req.taboos if t.strip()]
        boundary_summary = ""

        wb_notes = self._peek_open_notes(l1, {"whiteboard", "global"})
        if row["execution_mode"] == "real":
            parsed, _meta = await self._invoke_llm(
                project_id=project_id,
                slot="fast_utility",
                schema=_BoundaryLLMOutput,
                system_prompt=(
                    "你是游策工作台的灵感定界助手。请严格输出结构化 JSON，识别游戏想法的硬条件边界。"
                    "禁止提及任何具体游戏引擎或代码实现细节。"
                ),
                user_prompt=(
                    f"项目名称：{row['project_name']}\n"
                    f"灵感描述：{row['idea_text']}\n"
                    f"用户设定模式：{mode}\n"
                    f"单局时长：{session_duration}\n"
                    f"画风锁：{art_style_lock or '未指定'}\n"
                    f"参考作品：{reference_works}\n"
                    f"禁忌项：{taboos}\n"
                    f"时间预算：{req.time_budget_minutes} 分钟\n"
                    f"未落实注记：\n{self._format_notes_prompt(wb_notes)}"
                ),
                temperature=0.2,
            )
            if not art_style_lock and parsed.art_style_lock:
                art_style_lock = parsed.art_style_lock.strip()
            if not reference_works and parsed.reference_works:
                reference_works = [w.strip() for w in parsed.reference_works if w.strip()]
            if not taboos and parsed.taboos:
                taboos = [t.strip() for t in parsed.taboos if t.strip()]
            boundary_summary = parsed.summary.strip()
        else:
            if not art_style_lock:
                art_style_lock = "沉静暖金风格化 2D 矢量插画"
            boundary_summary = (
                f"已锁定「{row['project_name']}」为{'按原设细化' if mode == 'refine' else '多角度发散'}模式，"
                f"目标单局 {session_duration}，时间预算 {req.time_budget_minutes:.0f} 分钟。"
            )

        l1.hard_constraints = HardConstraints(
            mode=mode,
            reference_works=reference_works,
            session_duration=session_duration,
            art_style_lock=art_style_lock,
            taboos=taboos,
            pillar_order=pillar_order,
            time_budget_minutes=req.time_budget_minutes,
        )
        l1.whiteboards = _build_whiteboards(
            project_name=row["project_name"],
            idea_text=row["idea_text"],
            constraints=l1.hard_constraints,
        )
        self._clear_prefetch(project_id)
        self._ensure_pillars(l1)
        for p_sel in l1.pillars.values():
            if not p_sel.locked:
                p_sel.skipped = False
                p_sel.reroll_count = 0
                p_sel.seen_angles = []
                p_sel.prefetch_ready = False
                p_sel.primary_card_id = ""
        l1.current_pillar_index = 0
        l1.stage = "STEP1_IDEATION"
        self._consume_open_notes(l1, {"whiteboard"})

        l1 = self.projects.save_l1(
            project_id,
            l1,
            time_budget_minutes=req.time_budget_minutes,
        )
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_boundary_confirmed",
            actor="灵感定界器",
            title="Step 0 · 灵感定界完成",
            message=boundary_summary or "已锁定硬条件并生成 3 张初始 SVG 白板设计图。",
        )
        return l1

    # --- Side Channel: UserNote ("我想说") ---

    def add_note(self, project_id: str, req: L1NoteCreateRequest) -> L1State:
        _row, l1, _l2, _l3 = self.projects.load_all(project_id)
        note = UserNote(
            note_id=f"note_{uuid.uuid4().hex[:8]}",
            scope=req.scope,
            content=req.content.strip(),
            status="open",
            created_at=utc_now_iso(),
        )
        l1.notes.append(note)
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_note_added",
            actor="用户",
            title="已记录「我想说」注记",
            message=f"[{req.scope}] {_short_text(note.content, 60)}",
        )
        return l1

    # --- Step 1: Ideation Card Table ---

    def _mock_cards_for_pillar(
        self,
        *,
        project_name: str,
        idea_text: str,
        constraints: HardConstraints,
        pillar: PillarName,
        batch_tag: str,
        seen_angles: list[str] | None = None,
        upstream_titles: list[str] | None = None,
        round_index: int = 1,
    ) -> list[IdeationCard]:
        short_idea = _short_text(idea_text, 22)
        p_label = PILLAR_LABELS[pillar]
        catalog: dict[PillarName, list[tuple[str, str, str, str, Literal["green", "yellow", "red"], str]]] = {
            "gameplay": [
                (
                    f"单手节奏链：{project_name}",
                    f"玩家在每回合内围绕「{short_idea}」执行瞄准-触发-回收三步连击操作。",
                    "连续失误会重置倍率并抬升场景压迫值，逼迫玩家在稳健与贪分间权衡。",
                    "明明规则只需一秒上手，越到高倍区越像拆弹般屏息。",
                    "green",
                    "",
                ),
                (
                    "风险押注加倍局",
                    "每次达成小目标后可选择立即落袋或投入下一轮换取翻倍成长。",
                    "继续押注会冻结一次容错护盾，失败将退回上一安全节点。",
                    "极简操作却放大了每一次点击的心跳决策。",
                    "yellow",
                    "缩减为每局最多 2 次押注节点，降低平衡调整成本。",
                ),
                (
                    "双线同步微操",
                    "玩家同时操控两个互为镜像的主体在各自空间解谜并实时互换状态。",
                    "任一侧停滞超过 3 秒会同时消耗全局倒计时。",
                    "双手协作带来独特空间张力。",
                    "green",
                    "",
                ),
                (
                    "百人实时开放世界联机",
                    "让上百名玩家在同一张无缝大地图实时共建经济系统与领地攻防。",
                    "需要常驻多区同步并持续运营平衡。",
                    "宏大社交野心与轻体量单局冲突。",
                    "red",
                    "",
                ),
            ],
            "narrative": [
                (
                    "碎片化日志揭秘",
                    "每次完成关键节点解锁一条 1-2 句的角色手记，逐步拼出事件真相。",
                    "跳过手记不影响通关，但会错过隐藏结局提示。",
                    "轻快的短局节奏下藏着余味悠长的微悬疑。",
                    "green",
                    "",
                ),
                (
                    "双立场短对话抉择",
                    "在开局与结算前通过一句立场选择改变旁白语气和结局标签。",
                    "分支需控制为轻量化文本变量，避免膨胀成重型剧本。",
                    "同样的玩法闭环，不同立场玩出反差情绪。",
                    "yellow",
                    "限定为 2 处二选一关键对白与 3 种结局结语。",
                ),
                (
                    "无对白环境叙事",
                    "完全靠场景物件前后变化与角色动作姿态表达故事推进。",
                    "需要更高精度的视觉状态切换来保证信息可读。",
                    "零阅读负担却能传达极强的仪式感。",
                    "green",
                    "",
                ),
                (
                    "十万字多线网状史诗",
                    "为二十位配角编写完整独立支线和全语音过场演出。",
                    "体量远超单局时间预算与轻量化目标。",
                    "宏大叙事压垮短平快核心循环。",
                    "red",
                    "",
                ),
            ],
            "art": [
                (
                    f"剪影对比矢量风（{_short_text(constraints.art_style_lock or '暖金深炭', 10)}）",
                    "用高对比度主体剪影与简洁色块分层突出可交互目标和危险区。",
                    "放弃繁复纹理细节，依靠轮廓辨识度和受击色闪建立质感。",
                    "极简成本下反而呈现鲜明的桌面精品气质。",
                    "green",
                    "",
                ),
                (
                    "情绪随局势渐变色调",
                    "背景与UI主色从平静暖灰随危机进度平滑过渡至炽琥珀高对比态。",
                    "须严格控制对比度以确保文字和关键目标始终清晰可读。",
                    "无需额外复杂演出，颜色本身就在讲紧张感。",
                    "yellow",
                    "限定为常规、预警、高潮 3 套预设色板切换。",
                ),
                (
                    "手工纸感分层构图",
                    "角色、机关与远景通过微弱投影与错层视差形成纸艺剧场感。",
                    "每层要素数量需保持克制，突出前景唯一操作焦点。",
                    "温润手作氛围与紧张博弈形成迷人反差。",
                    "green",
                    "",
                ),
                (
                    "全场景影视级实时写实渲染",
                    "为全部道具制作高精度多角度写实贴图与逐帧电影光影。",
                    "制作周期与轻体量单局预算严重失配。",
                    "画质追求吞没玩法打磨时间。",
                    "red",
                    "",
                ),
            ],
            "audio": [
                (
                    "节拍阶梯反馈音效",
                    "随着连续命中或推进进度，提示音音高按五声音阶逐级上扬。",
                    "断连时必须给出清晰但不刺耳的低沉回落声作为负反馈。",
                    "闭着眼听音高就能判断自己正在接近爽点。",
                    "green",
                    "",
                ),
                (
                    "极简环境底噪与强交互拟音",
                    "背景保持低音量温暖底噪，仅在关键点击、撞击与结算时弹出清晰拟音。",
                    "需要严格管控同时发声数，避免高频操作造成听觉疲劳。",
                    "越安静的底色越能让每一次动作反馈显得脆爽。",
                    "green",
                    "",
                ),
                (
                    "动态情绪鼓点分层",
                    "在高潮阶段叠加轻快打击节拍提示时间紧迫与状态升格。",
                    "节奏切换须与体验拍点严丝合缝，不可无端嘈杂。",
                    "让普通结算瞬间拥有冲刺高光感。",
                    "yellow",
                    "仅保留基础拍与高潮加速拍两层节奏音。",
                ),
                (
                    "全程交响乐队实时分轨录制",
                    "为每个小关卡邀请真实乐团录制多变奏无缝交响原声。",
                    "远超当前轻量交付策略与周期预算。",
                    "过度铺张的音频成本拖垮主流程。",
                    "red",
                    "",
                ),
            ],
        }
        cards: list[IdeationCard] = []
        target_count = 6 if constraints.mode == "diverge" else 3
        picked_angles = pick_angles_for_roll(
            pillar,
            count=target_count,
            seen_angles=seen_angles or [],
            include_wildcard=(constraints.mode == "diverge"),
            seed_key=f"{project_name}:{pillar}:{batch_tag}:{round_index}",
        )
        upstream_hook = f"承接前置「{' + '.join(upstream_titles[:2])}」：" if upstream_titles else ""
        base_items = list(catalog[pillar])
        green_yellow = [item for item in base_items if item[4] != "red"]
        red_items = [item for item in base_items if item[4] == "red"]

        for idx, (angle_name, is_wild) in enumerate(picked_angles, start=1):
            tpl_title, tpl_action, tpl_cost, tpl_hook, tpl_tier, tpl_fix = green_yellow[
                (idx - 1 + round_index) % len(green_yellow)
            ]
            if round_index == 1 and idx <= len(green_yellow):
                card_title = f"{tpl_title} · {angle_name}" if is_wild else (
                    f"{tpl_title}（承接{upstream_titles[0][:8]}）" if upstream_titles and idx == 1 else tpl_title
                )
            else:
                card_title = f"{angle_name} · {p_label}"
            action_text = f"{upstream_hook}围绕「{angle_name}」设计：{tpl_action}" if (upstream_hook or round_index > 1 or idx > len(green_yellow)) else tpl_action
            hook_base = f"脑洞反差（{angle_name}）：{tpl_hook}" if is_wild else tpl_hook
            hook_text = f"与「{upstream_titles[0][:10]}」联动：{hook_base}" if upstream_titles else hook_base
            cards.append(
                IdeationCard(
                    card_id=f"card_{pillar}_{batch_tag}_{idx}",
                    pillar=pillar,
                    title=card_title,
                    concrete_action=action_text,
                    tradeoff_cost=tpl_cost,
                    contrast_hook=hook_text,
                    tier="yellow" if is_wild else tpl_tier,
                    downscale_fix=(tpl_fix or "限定为单局 1 处高光机制以控制范围。") if (is_wild or tpl_tier == "yellow") else "",
                    source_model="mock-flash",
                    angle_name=angle_name,
                    is_wildcard=is_wild,
                    round_index=round_index,
                )
            )
        # Include 1 over-scope red card so 0-token feasibility screening stays active on Roll 1
        if red_items and round_index == 1:
            r_title, r_action, r_cost, r_hook, r_tier, r_fix = red_items[0]
            cards.append(
                IdeationCard(
                    card_id=f"card_{pillar}_{batch_tag}_red",
                    pillar=pillar,
                    title=r_title,
                    concrete_action=r_action,
                    tradeoff_cost=r_cost,
                    contrast_hook=r_hook,
                    tier=r_tier,
                    downscale_fix=r_fix,
                    source_model="mock-flash",
                    angle_name="超预算体量风险",
                    is_wildcard=False,
                    round_index=round_index,
                )
            )
        return cards

    async def _generate_roll_batch(
        self,
        *,
        project_id: str,
        row: dict[str, Any],
        l1: L1State,
        pillar: PillarName,
        seen_angles: list[str],
        round_index: int,
        redraw: bool,
        batch_tag: str,
        notes: list[UserNote],
        silent_prefetch: bool = False,
    ) -> tuple[list[IdeationCard], list[str]]:
        """Generate one Roll batch (6 cards in diverge / 3 cards in refine).
        In real mode, fans out in parallel across multiple fast/Flash small models in the pool,
        injecting upstream locked pillar choices so every downstream card inherits prior picks.
        """
        target_count = 6 if l1.hard_constraints.mode == "diverge" else 3
        picked_angles = pick_angles_for_roll(
            pillar,
            count=target_count,
            seen_angles=seen_angles,
            include_wildcard=(l1.hard_constraints.mode == "diverge"),
            seed_key=f"{project_id}:{pillar}:{batch_tag}:{round_index}",
        )
        angle_names = [a for a, _ in picked_angles]
        upstream_text, upstream_titles = self._format_upstream_context(l1, pillar)

        if row["execution_mode"] != "real":
            cards = self._mock_cards_for_pillar(
                project_name=row["project_name"],
                idea_text=row["idea_text"],
                constraints=l1.hard_constraints,
                pillar=pillar,
                batch_tag=batch_tag,
                seen_angles=seen_angles,
                upstream_titles=upstream_titles,
                round_index=round_index,
            )
            used = [c.angle_name for c in cards if c.angle_name and c.tier != "red"]
            return cards, used or angle_names

        # Real mode: prefer parallel fan-out across fast/Flash small models in the pool
        list_flash_fn = getattr(self.llm_client, "list_fast_flash_models", None)
        invoke_entry_fn = getattr(self.llm_client, "invoke_structured_with_entry", None)
        flash_models = list_flash_fn("creative_review", target_count) if callable(list_flash_fn) else []

        if flash_models and callable(invoke_entry_fn):
            async def _deal_one(
                idx: int,
                angle_name: str,
                is_wild: bool,
                entry: Any,
            ) -> IdeationCard | None:
                wild_hint = "这是一张【脑洞反差视角】卡，鼓励打破常规但仍要能在 2D 小体量内落地。" if is_wild else "这是一张【常规高可读视角】卡，强调易上手与清晰反馈。"
                try:
                    item, meta = await invoke_entry_fn(
                        entry,
                        "creative_review",
                        _CardLLMItem,
                        (
                            "你是游策工作台的高速创意发牌小模型。请严格围绕给定切入视角，"
                            "并紧密承接用户已锁定的前置维度定调，只产出 1 张高质量概念卡。"
                            "必须包含 title、concrete_action（具体动作）、tradeoff_cost（博弈代价）、"
                            "contrast_hook（反差钩子）与 tier（green/yellow/red；yellow 必须附 downscale_fix）。"
                            "严禁提及任何游戏引擎或代码实现。"
                        ),
                        (
                            f"项目名称：{row['project_name']}\n"
                            f"灵感：{row['idea_text']}\n"
                            f"当前维度：{PILLAR_LABELS[pillar]} ({pillar})\n"
                            f"指定切入视角：{angle_name}（{wild_hint}）\n"
                            f"已锁定前置维度（必须承接并呼应）：\n{upstream_text}\n"
                            f"锁定硬条件：{l1.hard_constraints.model_dump(mode='json')}\n"
                            f"用户未落实注记：\n{self._format_notes_prompt(notes)}"
                        ),
                        project_id=project_id,
                        temperature=0.82 if (is_wild or redraw) else 0.65,
                    )
                    self._note_producer_meta(project_id, meta)
                    src = str(meta.get("model") or meta.get("model_id") or entry.display_name)
                    return IdeationCard(
                        card_id=f"card_{pillar}_{batch_tag}_{idx}",
                        pillar=pillar,
                        title=item.title.strip(),
                        concrete_action=item.concrete_action.strip(),
                        tradeoff_cost=item.tradeoff_cost.strip(),
                        contrast_hook=item.contrast_hook.strip(),
                        tier=item.tier,
                        downscale_fix=(item.downscale_fix.strip() or "收窄变体数量，保留单一核心体验。")
                        if item.tier == "yellow"
                        else item.downscale_fix.strip(),
                        source_model=src,
                        angle_name=angle_name,
                        is_wildcard=is_wild,
                        round_index=round_index,
                    )
                except WorkbenchError:
                    raise
                except Exception:
                    return None

            coros = [
                _deal_one(i, angle_name, is_wild, flash_models[(i - 1) % len(flash_models)])
                for i, (angle_name, is_wild) in enumerate(picked_angles, start=1)
            ]
            results = await asyncio.gather(*coros, return_exceptions=True)
            cards_ok: list[IdeationCard] = []
            first_wb_err: WorkbenchError | None = None
            for res in results:
                if isinstance(res, IdeationCard):
                    cards_ok.append(res)
                elif isinstance(res, WorkbenchError) and first_wb_err is None:
                    first_wb_err = res
            if cards_ok:
                return cards_ok, angle_names
            if first_wb_err is not None and not silent_prefetch:
                self.projects.record_model_failure_attention(
                    project_id, layer="l1", slot="creative_review", error=first_wb_err
                )
                raise first_wb_err

        # Single structured call fallback (also used by unit-test stubs)
        angles_prompt = "、".join(
            f"{a}（{'脑洞' if w else '常规'}）" for a, w in picked_angles
        )
        parsed, meta = await self._invoke_llm(
            project_id=project_id,
            slot="creative_review",
            schema=_DealCardsLLMOutput,
            system_prompt=(
                f"你是游策工作台的创意发牌师与可行性判官。请为指定设计支柱生成 {target_count} 张候选概念卡，"
                "必须紧密承接前置已锁定维度定调并呼应各自切入视角；每张卡包含 concrete_action（具体动作）、"
                "tradeoff_cost（博弈代价）、contrast_hook（反差钩子），并标注 tier（green/yellow/red）。"
                "yellow 必须附一句 downscale_fix 缩水改法；严禁提及任何具体引擎或代码实现。"
            ),
            user_prompt=(
                f"项目名称：{row['project_name']}\n"
                f"灵感：{row['idea_text']}\n"
                f"当前支柱：{PILLAR_LABELS[pillar]} ({pillar})\n"
                f"本批切入视角：{angles_prompt}\n"
                f"已锁定前置维度（必须承接并影响本批卡牌设计）：\n{upstream_text}\n"
                f"是否重抽：{redraw}\n"
                f"锁定硬条件：{l1.hard_constraints.model_dump(mode='json')}\n"
                f"未落实注记：\n{self._format_notes_prompt(notes)}"
            ),
            temperature=0.75 if redraw else 0.55,
        )
        source_model = str(meta.get("model_id") or meta.get("model") or "creative_review")
        raw_cards: list[IdeationCard] = []
        for i, c in enumerate(parsed.cards, start=1):
            ang_name, is_wild = picked_angles[(i - 1) % len(picked_angles)]
            raw_cards.append(
                IdeationCard(
                    card_id=f"card_{pillar}_{batch_tag}_{i}",
                    pillar=pillar,
                    title=c.title.strip(),
                    concrete_action=c.concrete_action.strip(),
                    tradeoff_cost=c.tradeoff_cost.strip(),
                    contrast_hook=c.contrast_hook.strip(),
                    tier=c.tier,
                    downscale_fix=(c.downscale_fix.strip() or "收窄变体数量，保留单一核心体验。")
                    if c.tier == "yellow"
                    else c.downscale_fix.strip(),
                    source_model=source_model,
                    angle_name=ang_name,
                    is_wildcard=is_wild,
                    round_index=round_index,
                )
            )
        return raw_cards, angle_names

    def _schedule_prefetch(self, project_id: str, pillar: PillarName, next_round: int) -> None:
        key = (project_id, pillar)
        if key in self._prefetch_cache:
            return
        existing = self._prefetch_tasks.get(key)
        if existing is not None and not existing.done():
            return

        async def _bg() -> None:
            try:
                row, l1_cur, _l2, _l3 = self.projects.load_all(project_id)
                if l1_cur.stage != "STEP1_IDEATION":
                    return
                self._ensure_pillars(l1_cur)
                sel_cur = l1_cur.pillars.get(pillar)
                if not sel_cur or sel_cur.locked:
                    return
                # In real mode, only background-prefetch when fast/flash models are actually ready
                if row["execution_mode"] == "real":
                    list_flash_fn = getattr(self.llm_client, "list_fast_flash_models", None)
                    if not callable(list_flash_fn) or not list_flash_fn("creative_review", 4):
                        return
                notes = self._peek_open_notes(l1_cur, {"fusion", "global"})
                cards, used_angles = await self._generate_roll_batch(
                    project_id=project_id,
                    row=row,
                    l1=l1_cur,
                    pillar=pillar,
                    seen_angles=list(sel_cur.seen_angles),
                    round_index=next_round,
                    redraw=True,
                    batch_tag=uuid.uuid4().hex[:4],
                    notes=notes,
                    silent_prefetch=True,
                )
                if cards:
                    self._prefetch_cache[key] = (cards, used_angles)
                    self.event_bus.emit_layer_sync(project_id, "l1", l1_cur.revision)
            except asyncio.CancelledError:
                return
            except Exception:
                return
            finally:
                if self._prefetch_tasks.get(key) is asyncio.current_task():
                    self._prefetch_tasks.pop(key, None)

        try:
            loop = asyncio.get_running_loop()
            self._prefetch_tasks[key] = loop.create_task(_bg())
        except RuntimeError:
            return

    async def deal_cards(self, project_id: str, req: L1DealRequest) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法重新发牌。")
        self._ensure_pillars(l1)
        order = l1.hard_constraints.pillar_order
        idx = max(0, min(l1.current_pillar_index, len(order) - 1))
        pillar: PillarName = req.pillar or order[idx]
        sel = l1.pillars[pillar]

        preserved_tray_cards: list[IdeationCard] = []
        if req.redraw and sel.tray_card_ids:
            tray_set = set(sel.tray_card_ids)
            preserved_tray_cards = [c for c in sel.dealt_cards if c.card_id in tray_set]

        if req.redraw:
            sel.reroll_count += 1
        round_index = sel.reroll_count + 1
        key = (project_id, pillar)
        used_prefetch = False
        raw_cards: list[IdeationCard] = []
        used_angles: list[str] = []

        if req.redraw:
            cached = self._prefetch_cache.pop(key, None)
            if cached is not None:
                raw_cards, used_angles = cached
                used_prefetch = True
            else:
                inflight = self._prefetch_tasks.get(key)
                if inflight is not None and not inflight.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(inflight), timeout=25.0)
                    except Exception:
                        pass
                    cached2 = self._prefetch_cache.pop(key, None)
                    if cached2 is not None:
                        raw_cards, used_angles = cached2
                        used_prefetch = True

        if not raw_cards:
            batch_tag = uuid.uuid4().hex[:4]
            notes = self._peek_open_notes(l1, {"fusion", "global"})
            raw_cards, used_angles = await self._generate_roll_batch(
                project_id=project_id,
                row=row,
                l1=l1,
                pillar=pillar,
                seen_angles=list(sel.seen_angles),
                round_index=round_index,
                redraw=req.redraw,
                batch_tag=batch_tag,
                notes=notes,
            )

        for c in raw_cards:
            c.round_index = round_index
        seen_set = set(sel.seen_angles)
        for ang in used_angles:
            if ang and ang not in seen_set:
                sel.seen_angles.append(ang)
                seen_set.add(ang)

        # 0-token feasibility filter: red cards go straight to eliminated_cards
        kept: list[IdeationCard] = list(preserved_tray_cards)
        seen_ids = {c.card_id for c in kept}
        eliminated_ids = {c.card_id for c in sel.eliminated_cards}
        for card in raw_cards:
            if card.tier == "red":
                if card.card_id not in eliminated_ids:
                    sel.eliminated_cards.append(card)
                    eliminated_ids.add(card.card_id)
            else:
                if card.card_id not in seen_ids:
                    if card.tier == "yellow" and not card.downscale_fix:
                        card.downscale_fix = "保留核心交互，缩减外围变体数量。"
                    kept.append(card)
                    seen_ids.add(card.card_id)

        sel.dealt_cards = kept
        # Keep tray_card_ids valid and persistent across redraws
        valid_ids = {c.card_id for c in sel.dealt_cards}
        sel.tray_card_ids = [cid for cid in sel.tray_card_ids if cid in valid_ids]
        if sel.primary_card_id not in sel.tray_card_ids:
            sel.primary_card_id = sel.tray_card_ids[0] if sel.tray_card_ids else ""
        sel.prefetch_ready = False

        if l1.stage == "STEP0_BOUNDARY":
            l1.stage = "STEP1_IDEATION"
        l1 = self.projects.save_l1(project_id, l1)

        # Schedule silent background prefetch of the next Roll batch so next Reroll is instant!
        self._schedule_prefetch(project_id, pillar, round_index + 1)

        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_cards_dealt",
            actor="创意发牌小组",
            title=f"Step 1 · 「{PILLAR_LABELS[pillar]}」{'秒换预加载批' if used_prefetch else ('重抽' if req.redraw else '发牌')}完成",
            message=(
                f"第 {round_index} 轮保留 {len(sel.dealt_cards)} 张候选卡（托盘保留 {len(preserved_tray_cards)} 张），"
                f"已看 {len(sel.seen_angles)}/48 视角，0-Token 初筛移除 {len(sel.eliminated_cards)} 张红卡。"
            ),
        )
        return l1

    def update_tray(self, project_id: str, req: L1TrayUpdateRequest) -> L1State:
        _row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法调整选牌托盘。")
        self._ensure_pillars(l1)
        sel = l1.pillars[req.pillar]
        valid_ids = {c.card_id for c in sel.dealt_cards}
        deduped: list[str] = []
        for cid in req.card_ids:
            if cid in valid_ids and cid not in deduped:
                deduped.append(cid)
        sel.tray_card_ids = deduped
        if sel.primary_card_id not in deduped:
            sel.primary_card_id = deduped[0] if deduped else ""
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_tray_updated",
            actor="用户",
            title="选牌托盘已更新",
            message=f"「{PILLAR_LABELS[req.pillar]}」托盘当前保留 {len(deduped)} 张卡片。",
        )
        return l1

    async def fuse_tray(self, project_id: str, req: L1FuseRequest) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        self._ensure_pillars(l1)
        sel = l1.pillars[req.pillar]
        card_map = {c.card_id: c for c in sel.dealt_cards}
        tray_cards = [card_map[cid] for cid in sel.tray_card_ids if cid in card_map]
        if not tray_cards:
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l1",
                meaning="选牌托盘为空，请先将中意卡片放入托盘后再发起融合检验。",
            )

        notes = self._peek_open_notes(l1, {"fusion"})
        primary_id = (
            req.primary_card_id
            if req.primary_card_id and req.primary_card_id in sel.tray_card_ids
            else (sel.primary_card_id if sel.primary_card_id in sel.tray_card_ids else tray_cards[0].card_id)
        )
        sel.primary_card_id = primary_id
        upstream_text, upstream_titles = self._format_upstream_context(l1, req.pillar)

        if len(tray_cards) == 1:
            sel.fusion_results = []
            up_tail = f"，并承接前置「{upstream_titles[0]}」" if upstream_titles else ""
            sel.fusion_summary = f"当前托盘聚焦单卡「{tray_cards[0].title}」{up_tail}，可直接锁定该支柱或再添一卡检验张力。"
        elif row["execution_mode"] == "real":
            cards_desc = "\n".join(
                f"- {'【主卡】' if c.card_id == primary_id else '【辅卡】'} {c.card_id}《{c.title}》（{c.tier}）：动作={c.concrete_action}；代价={c.tradeoff_cost}；钩子={c.contrast_hook}"
                for c in tray_cards
            )
            parsed, _meta = await self._invoke_llm(
                project_id=project_id,
                slot="creative_review",
                schema=_FusionLLMOutput,
                system_prompt=(
                    "你是游策工作台的卡片融合判官。请结合已锁定前置维度定调，对托盘中的主卡与辅卡做两两兼容检验，"
                    "verdict 仅允许 compatible / adjustable_with_constraint / mutually_exclusive，"
                    "并给出 concise fusion_summary 定调摘要。禁止提及任何具体游戏引擎实现。"
                ),
                user_prompt=(
                    f"项目：{row['project_name']}\n"
                    f"支柱：{PILLAR_LABELS[req.pillar]}\n"
                    f"已锁定前置维度（必须兼容并承接）：\n{upstream_text}\n"
                    f"托盘卡片：\n{cards_desc}\n"
                    f"融合注记：\n{self._format_notes_prompt(notes)}"
                ),
                temperature=0.35,
            )
            sel.fusion_results = parsed.pairs
            sel.fusion_summary = parsed.fusion_summary.strip()
        else:
            pairs: list[FusionPairVerdict] = []
            primary_card = card_map.get(primary_id, tray_cards[0])
            for i in range(len(tray_cards)):
                for j in range(i + 1, len(tray_cards)):
                    ca, cb = tray_cards[i], tray_cards[j]
                    if ca.tier == "yellow" or cb.tier == "yellow":
                        pairs.append(
                            FusionPairVerdict(
                                card_a_id=ca.card_id,
                                card_b_id=cb.card_id,
                                verdict="adjustable_with_constraint",
                                reason=f"「{ca.title}」与「{cb.title}」体验互补，但须收束并发复杂度以保住单局节奏。",
                                constraint_tip=f"以「{primary_card.title}」为主轴前台，次机制降为阶段性触发。",
                            )
                        )
                    else:
                        pairs.append(
                            FusionPairVerdict(
                                card_a_id=ca.card_id,
                                card_b_id=cb.card_id,
                                verdict="compatible",
                                reason=f"「{ca.title}」与「{cb.title}」共享清晰反馈节奏，可直接叠加。",
                                constraint_tip="",
                            )
                        )
            sel.fusion_results = pairs
            note_tail = f"（已吸纳融合注记 {len(notes)} 条）" if notes else ""
            up_tail = f"，并紧密承接「{upstream_titles[0]}」" if upstream_titles else ""
            sel.fusion_summary = (
                f"以「{primary_card.title}」为主轴完成 {len(pairs)} 组融合检验{up_tail}，"
                f"整体可协同成型并保留核心辨识度{note_tail}。"
            )

        self._consume_open_notes(l1, {"fusion"})
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_tray_fused",
            actor="融合判官",
            title=f"「{PILLAR_LABELS[req.pillar]}」融合检验完成",
            message=sel.fusion_summary,
        )
        return l1

    def lock_pillar(self, project_id: str, req: L1LockPillarRequest) -> L1State:
        _row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法重新锁定支柱。")
        self._ensure_pillars(l1)
        order = l1.hard_constraints.pillar_order
        if req.pillar not in order:
            order.append(req.pillar)
        sel = l1.pillars[req.pillar]

        if req.skip:
            # 跳过当前维度（由主策划承接已锁定维度自动直出补全）
            has_other_locked = any(
                l1.pillars[p].locked and not l1.pillars[p].skipped
                for p in order
                if p != req.pillar
            )
            if not has_other_locked and len(order) <= 1:
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l1",
                    meaning="至少需要先锁定 1 个核心重点维度，其余维度方可跳过直出。",
                )
            sel.locked = True
            sel.skipped = True
            sel.locked_card_ids = []
            sel.primary_card_id = ""
        else:
            valid_ids = {c.card_id for c in sel.dealt_cards}
            chosen = [cid for cid in dict.fromkeys(req.card_ids) if cid in valid_ids]
            if not chosen:
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l1",
                    meaning="所选卡片不在当前候选池中，请先发牌后再锁定支柱。",
                )
            sel.locked = True
            sel.skipped = False
            sel.locked_card_ids = chosen
            sel.tray_card_ids = list(dict.fromkeys(list(sel.tray_card_ids) + chosen))
            if req.primary_card_id and req.primary_card_id in chosen:
                sel.primary_card_id = req.primary_card_id
            elif sel.primary_card_id not in chosen:
                sel.primary_card_id = chosen[0]

        # Clear stale prefetch for this pillar (and any downstream pillars whose context just changed!)
        cur_idx = order.index(req.pillar)
        for p_clear in order[cur_idx:]:
            self._clear_prefetch(project_id, p_clear)
            l1.pillars[p_clear].prefetch_ready = False

        # Support "+ 顺延加选" optional extra pillar extension
        if req.next_pillar and req.next_pillar in ALL_PILLARS:
            if req.next_pillar not in order:
                order.append(req.next_pillar)
            else:
                l1.pillars[req.next_pillar].locked = False
                l1.pillars[req.next_pillar].skipped = False
            self._clear_prefetch(project_id, req.next_pillar)

        next_unlocked = next(
            (i for i, p in enumerate(order) if not l1.pillars[p].locked),
            None,
        )
        if next_unlocked is None:
            l1.stage = "STEP2_SKELETON"
            l1.current_pillar_index = max(0, len(order) - 1)
            unselected = [PILLAR_LABELS[p] for p in ALL_PILLARS if p not in order or l1.pillars[p].skipped]
            extra_note = f"（{'、'.join(unselected)} 将由主策划承接核心方向自动直出）" if unselected else ""
            msg = f"全部重点维度已锁定{extra_note}，自动推进至 Step 2 唯一骨架与圆桌评审。"
        else:
            l1.current_pillar_index = next_unlocked
            l1.stage = "STEP1_IDEATION"
            action_verb = "跳过" if req.skip else "锁定"
            msg = f"已{action_verb}「{PILLAR_LABELS[req.pillar]}」，下一维度为「{PILLAR_LABELS[order[next_unlocked]]}」。"

        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_pillar_locked",
            actor="用户",
            title=f"已{'跳过' if req.skip else '锁定'}维度 · {PILLAR_LABELS[req.pillar]}",
            message=msg,
        )
        return l1

    def unlock_pillar(self, project_id: str, req: L1UnlockPillarRequest) -> L1State:
        _row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage == "FROZEN":
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l1",
                meaning="策划案已冻结，如需变更请通过 L2 受控改案单升版。",
            )
        self._ensure_pillars(l1)
        order = l1.hard_constraints.pillar_order
        if req.pillar not in order:
            order.append(req.pillar)
        idx = order.index(req.pillar)
        unlocked_names: list[str] = []
        for downstream in order[idx:]:
            dsel = l1.pillars[downstream]
            dsel.locked = False
            dsel.skipped = False
            dsel.locked_card_ids = []
            dsel.prefetch_ready = False
            self._clear_prefetch(project_id, downstream)
            unlocked_names.append(PILLAR_LABELS[downstream])
        l1.current_pillar_index = idx
        l1.stage = "STEP1_IDEATION"
        l1.skeleton.frozen = False

        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_pillar_unlocked",
            actor="用户",
            title="已解锁上游支柱并回溯",
            message=f"已解锁：{'、'.join(unlocked_names)}，可重新发牌与选牌。",
        )
        return l1

    # --- Step 2: Single Skeleton & 4-Seat Roundtable ---

    def _summarize_locked_pillars(self, l1: L1State) -> str:
        lines: list[str] = []
        for p in l1.hard_constraints.pillar_order:
            sel = l1.pillars.get(p)
            if not sel:
                continue
            if sel.skipped:
                lines.append(f"- {PILLAR_LABELS[p]}：用户选择跳过，请主策划承接其他已锁定重点自动直出补全")
                continue
            cmap = {c.card_id: c for c in sel.dealt_cards}
            picked = [cmap[cid] for cid in sel.locked_card_ids if cid in cmap]
            primary_id = sel.primary_card_id or (picked[0].card_id if picked else "")
            summary = "、".join(
                f"{'【主卡】' if c.card_id == primary_id else '【辅卡】'}{c.title}（{c.concrete_action}）"
                for c in picked
            ) or "未锁定"
            fusion_tail = f"｜融合定调：{sel.fusion_summary}" if sel.fusion_summary else ""
            lines.append(f"- {PILLAR_LABELS[p]}：{summary}{fusion_tail}")
        unselected = [p for p in ALL_PILLARS if p not in l1.hard_constraints.pillar_order]
        for p in unselected:
            lines.append(f"- {PILLAR_LABELS[p]}：未单独选牌（重点聚焦其他维度），请主策划承接上方核心定调直接推导补全")
        return "\n".join(lines)

    async def draft_skeleton(self, project_id: str) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage in ("STEP0_BOUNDARY", "STEP1_IDEATION"):
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l1",
                meaning="尚未完成重点维度选牌锁定，不能起草唯一骨架。",
            )
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法重新起草骨架。")

        notes = self._peek_open_notes(l1, {"review", "whiteboard", "global"})
        if row["execution_mode"] == "real":
            parsed, _meta = await self._invoke_llm(
                project_id=project_id,
                slot="architect",
                schema=_SkeletonLLMOutput,
                system_prompt=(
                    "你是游策工作台的唯一主策划。请根据锁定支柱起草方案骨架 v0，"
                    "包含 pitch_10s（10秒卖点）、恰好 4 条 experience_beats（4拍横向体验流）、"
                    "4-5 个 module_id 唯一的模块、以及 2-4 个 highlight_anchors（核心亮点人工检验锚点，"
                    "kind 仅限 core_loop / visual_tone / key_climax / ending_loop）。"
                    "严禁提及任何具体引擎或代码实现细节。"
                ),
                user_prompt=(
                    f"项目名称：{row['project_name']}\n"
                    f"灵感：{row['idea_text']}\n"
                    f"硬条件：{l1.hard_constraints.model_dump(mode='json')}\n"
                    f"已锁定支柱：\n{self._summarize_locked_pillars(l1)}\n"
                    f"用户注记：\n{self._format_notes_prompt(notes)}"
                ),
                temperature=0.45,
            )
            l1.skeleton = SkeletonDraft(
                version="v0",
                pitch_10s=parsed.pitch_10s.strip(),
                experience_beats=parsed.experience_beats,
                modules=parsed.modules,
                highlight_anchors=parsed.highlight_anchors,
                design_decisions=parsed.design_decisions,
                frozen=False,
            )
        else:
            name = row["project_name"]
            idea_short = _short_text(row["idea_text"], 28)
            style = l1.hard_constraints.art_style_lock or "暖金深炭风格化矢量"
            picked_summary_bits: list[str] = []
            for p in l1.hard_constraints.pillar_order:
                psel = l1.pillars.get(p)
                if psel and psel.locked and not psel.skipped:
                    cmap = {c.card_id: c for c in psel.dealt_cards}
                    titles = [cmap[cid].title for cid in psel.locked_card_ids if cid in cmap]
                    if titles:
                        picked_summary_bits.append(f"{PILLAR_LABELS[p]}「{' + '.join(titles)}」")
            auto_derived_pillars = [
                PILLAR_LABELS[p]
                for p in ALL_PILLARS
                if p not in l1.hard_constraints.pillar_order or l1.pillars.get(p, PillarSelection(pillar=p)).skipped
            ]
            picked_clause = f"，融合{'与'.join(picked_summary_bits)}" if picked_summary_bits else ""
            derived_decision = (
                f"重点聚焦「{'、'.join(PILLAR_LABELS[p] for p in l1.hard_constraints.pillar_order if not l1.pillars.get(p, PillarSelection(pillar=p)).skipped)}」，"
                f"其余维度（{'、'.join(auto_derived_pillars)}）由主策划承接核心定调自动直出对齐。"
                if auto_derived_pillars
                else "四维度已全部完成逐维承接定调。"
            )
            l1.skeleton = SkeletonDraft(
                version="v0",
                pitch_10s=(
                    f"《{name}》是一款主打「{idea_short}」的 {l1.hard_constraints.session_duration} 轻策略体验{picked_clause}："
                    f"开局 3 秒看懂操作，以高对比 {style} 视觉和递进音效反馈托举每一次风险与回报抉择。"
                ),
                experience_beats=[
                    ExperienceBeat(
                        beat_index=1,
                        stage_label="开局 3 秒",
                        player_action="进入主界面即见核心目标与唯一主操作区",
                        system_feedback="高亮引导脉冲与清脆起手音提示首次行动",
                        emotion_goal="零困惑立刻上手",
                    ),
                    ExperienceBeat(
                        beat_index=2,
                        stage_label="核心操作与反馈",
                        player_action="执行瞄准、触发与资源回收的核心循环",
                        system_feedback="同步呈现色闪、位移反馈与阶梯音高提示",
                        emotion_goal="建立顺滑爽感节奏",
                    ),
                    ExperienceBeat(
                        beat_index=3,
                        stage_label="爽点与风险抉择",
                        player_action="在连击加倍与稳健保底之间作出临场取舍",
                        system_feedback="色调推进至预警高对比态并叠加心跳节拍",
                        emotion_goal="点燃博弈紧张高潮",
                    ),
                    ExperienceBeat(
                        beat_index=4,
                        stage_label="结算与重开动机",
                        player_action="查看战绩评语、短对白结局并决定再开一局",
                        system_feedback="展示可挑战的更高评价门槛与一键重开入口",
                        emotion_goal="留有余味促发重玩",
                    ),
                ],
                modules=[
                    SkeletonModule(
                        module_id="mod_core_loop",
                        name="核心操作闭环",
                        summary=f"承载《{name}》的主要输入响应、回合推进与状态切换规则。",
                        interaction_contract="输出当前状态快照、得分变化与触发反馈事件供舞台和结算模块消费。",
                        depends_on=[],
                    ),
                    SkeletonModule(
                        module_id="mod_visual_stage",
                        name="视觉舞台与界面",
                        summary=f"以「{style}」呈现场景分层、状态提示与清晰 HUD 布局。",
                        interaction_contract="订阅核心状态快照与反馈事件，刷新角色姿态、预警色调与提示文案。",
                        depends_on=["mod_core_loop"],
                    ),
                    SkeletonModule(
                        module_id="mod_challenge_wave",
                        name="挑战波次与节奏",
                        summary="按时间进度编排难度梯度、风险押注节点与高潮事件。",
                        interaction_contract="向核心闭环注入阶段参数与突发考验，并同步通知音频切换节拍层。",
                        depends_on=["mod_core_loop"],
                    ),
                    SkeletonModule(
                        module_id="mod_scoring_end",
                        name="结算评价与重开",
                        summary="统计单局表现、匹配结局评语与重开引导流程。",
                        interaction_contract="读取终局指标并产出结算清单与一键重开指令。",
                        depends_on=["mod_core_loop", "mod_challenge_wave"],
                    ),
                ],
                highlight_anchors=[
                    HighlightAnchor(
                        anchor_id="anchor_core_loop",
                        title="核心操作闭环手感",
                        kind="core_loop",
                        description="决定玩家前 30 秒是否觉得顺手、清晰、有继续玩的欲望。",
                        related_module_ids=["mod_core_loop"],
                        player_check_hint="试玩 30 秒内是否能零教程完成一次完整操作与正向反馈？",
                    ),
                    HighlightAnchor(
                        anchor_id="anchor_visual_tone",
                        title="主视觉风格定调",
                        kind="visual_tone",
                        description="锁定整体配色对比度、主体辨识度与沉静卡牌桌氛围一致性。",
                        related_module_ids=["mod_visual_stage"],
                        player_check_hint="第一眼是否清晰分辨操作主角、互动目标与风险提示？",
                    ),
                    HighlightAnchor(
                        anchor_id="anchor_key_climax",
                        title="高潮风险抉择点",
                        kind="key_climax",
                        description="呈现加倍博弈与节奏升温带来的关键情绪峰值。",
                        related_module_ids=["mod_challenge_wave", "mod_scoring_end"],
                        player_check_hint="高潮阶段是否能明显感受到紧张度上升与回报诱惑？",
                    ),
                ],
                design_decisions=[
                    derived_decision,
                    f"保持单局时长在 {l1.hard_constraints.session_duration} 内，拒绝臃肿外围系统。",
                    "所有美术与音频均通过逻辑资产标识关联，与具体运行载体解耦。",
                ],
                frozen=False,
            )

        l1.review_tickets = []
        l1.conflicts = []
        l1.stage = "STEP2_SKELETON"
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_skeleton_drafted",
            actor="主策划",
            title="Step 2 · 唯一骨架 v0 起草完成",
            message=f"已输出 4 拍体验流、{len(l1.skeleton.modules)} 个模块与 {len(l1.skeleton.highlight_anchors)} 处亮点锚点。",
        )
        return l1

    async def run_roundtable_review(self, project_id: str) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if not l1.skeleton.modules:
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="请先起草唯一骨架 v0 再启动圆桌评审。")
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法重新发起圆桌评审。")

        tickets: list[ReviewTicket] = []
        conflicts: list[ConflictItem] = []

        if row["execution_mode"] == "real":
            list_flash_fn = getattr(self.llm_client, "list_fast_flash_models", None)
            invoke_entry_fn = getattr(self.llm_client, "invoke_structured_with_entry", None)
            flash_models = (
                list_flash_fn("creative_review", len(_SEAT_ORDER))
                if callable(list_flash_fn)
                else []
            )
            completed_seats = 0

            # Build compact skeleton digest so reasoning/flash reviewers answer fast without length truncation
            skel_brief = {
                "pitch_10s": l1.skeleton.pitch_10s,
                "beats": [
                    f"{b.beat_index}.{b.stage_label}: {b.player_action} -> {b.system_feedback}"
                    for b in l1.skeleton.experience_beats
                ],
                "modules": [
                    {"id": m.module_id, "name": m.name, "summary": m.summary}
                    for m in l1.skeleton.modules
                ],
                "anchors": [
                    {"id": a.anchor_id, "title": a.title, "hint": a.player_check_hint}
                    for a in l1.skeleton.highlight_anchors
                ],
            }

            async def _review_seat(
                seat_idx: int,
                seat: Literal["player_experience", "narrative", "engineering_feasibility", "art_scope"],
            ) -> tuple[str, _SeatReviewLLMOutput]:
                nonlocal completed_seats
                sys_prompt = (
                    f"你是游策工作台圆桌评审团的「{SEAT_LABELS[seat]}」，请独立盲审方案骨架并提出 1-2 条精炼修改单"
                    "（每条 issue/suggestion 简明扼要，控制在 50 字内，勿长篇大论）。"
                    "若存在跨部门硬冲突请设 is_cross_conflict=true 并填写 conflict_title、left_position、"
                    "right_position、ai_compromise、pillar_rule_proposal。禁止提及任何引擎实现细节。"
                )
                usr_prompt = (
                    f"项目：{row['project_name']}\n"
                    f"单局时长：{l1.hard_constraints.session_duration}｜时间预算：{l1.hard_constraints.time_budget_minutes:.0f} 分钟\n"
                    f"画风锁：{l1.hard_constraints.art_style_lock or '不限'}｜禁忌：{l1.hard_constraints.taboos}\n"
                    f"骨架摘要：{json.dumps(skel_brief, ensure_ascii=False)}"
                )
                if flash_models and callable(invoke_entry_fn):
                    entry = flash_models[seat_idx % len(flash_models)]
                    try:
                        parsed, _meta = await invoke_entry_fn(
                            entry,
                            "creative_review",
                            _SeatReviewLLMOutput,
                            sys_prompt,
                            usr_prompt,
                            project_id=project_id,
                            temperature=0.4,
                        )
                        self._note_producer_meta(project_id, _meta)
                    except WorkbenchError as err:
                        self.projects.record_model_failure_attention(
                            project_id, layer="l1", slot="creative_review", error=err
                        )
                        raise
                else:
                    parsed, _meta = await self._invoke_llm(
                        project_id=project_id,
                        slot="creative_review",
                        schema=_SeatReviewLLMOutput,
                        system_prompt=sys_prompt,
                        user_prompt=usr_prompt,
                        temperature=0.4,
                    )
                completed_seats += 1
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l1",
                    kind="l1_seat_reviewed",
                    actor=SEAT_LABELS[seat],
                    title=f"圆桌盲评进度 ({completed_seats}/{len(_SEAT_ORDER)})",
                    message=f"{SEAT_LABELS[seat]}已完成评审，提出 {len(parsed.tickets)} 条意见。",
                )
                return seat, parsed

            results = await asyncio.gather(*(_review_seat(i, s) for i, s in enumerate(_SEAT_ORDER)))
            t_idx = 1
            c_idx = 1
            for seat, out in results:
                for raw in out.tickets:
                    if raw.is_cross_conflict:
                        conflicts.append(
                            ConflictItem(
                                conflict_id=f"conf_{c_idx}",
                                title=raw.conflict_title.strip() or f"{SEAT_LABELS[seat]}跨席位冲突",
                                left_seat=SEAT_LABELS[seat],
                                left_position=raw.left_position.strip() or raw.issue.strip(),
                                right_seat=raw.conflict_with_seat.strip() or "美术控量席",
                                right_position=raw.right_position.strip() or raw.suggestion.strip(),
                                ai_compromise=raw.ai_compromise.strip() or raw.suggestion.strip(),
                                pillar_rule_proposal=raw.pillar_rule_proposal.strip() or "优先保障核心玩法闭环可读性。",
                                status="open",
                            )
                        )
                        c_idx += 1
                    else:
                        tickets.append(
                            ReviewTicket(
                                ticket_id=f"tkt_{t_idx}",
                                seat=seat,  # type: ignore[arg-type]
                                seat_label=SEAT_LABELS[seat],
                                severity=raw.severity,
                                target_module_id=raw.target_module_id.strip(),
                                issue=raw.issue.strip(),
                                suggestion=raw.suggestion.strip(),
                                pile="A",
                                status="open",
                            )
                        )
                        t_idx += 1
        else:
            first_mod = l1.skeleton.modules[0].module_id
            stage_mod = l1.skeleton.modules[1].module_id if len(l1.skeleton.modules) > 1 else first_mod
            wave_mod = l1.skeleton.modules[2].module_id if len(l1.skeleton.modules) > 2 else first_mod
            tickets = [
                ReviewTicket(
                    ticket_id="tkt_1",
                    seat="player_experience",
                    seat_label=SEAT_LABELS["player_experience"],
                    severity="major",
                    target_module_id=first_mod,
                    issue="首次进入游戏时若没有醒目目标指示，新手前 3 秒可能犹豫。",
                    suggestion="开局第 1 拍增加一次高亮引导脉冲并在首次操作成功后淡出。",
                    pile="A",
                    status="open",
                ),
                ReviewTicket(
                    ticket_id="tkt_2",
                    seat="narrative",
                    seat_label=SEAT_LABELS["narrative"],
                    severity="minor",
                    target_module_id=stage_mod,
                    issue="结算页情绪收束略平，缺少与玩家表现挂钩的一句话评语。",
                    suggestion="根据终局档位配置 3 组简洁反差感结语，强化重开欲。",
                    pile="A",
                    status="open",
                ),
                ReviewTicket(
                    ticket_id="tkt_3",
                    seat="engineering_feasibility",
                    seat_label=SEAT_LABELS["engineering_feasibility"],
                    severity="minor",
                    target_module_id=wave_mod,
                    issue="挑战波次参数应明确上限区间，防止后期难度突变失衡。",
                    suggestion="在需求中写死常规/高潮两段明确数值节奏区间。",
                    pile="A",
                    status="open",
                ),
                ReviewTicket(
                    ticket_id="tkt_4",
                    seat="art_scope",
                    seat_label=SEAT_LABELS["art_scope"],
                    severity="minor",
                    target_module_id=stage_mod,
                    issue="情绪变色过渡若采用逐帧重绘可能放大美术工作量。",
                    suggestion="收敛为常规、预警、高潮 3 套明晰色板按阶段切换。",
                    pile="A",
                    status="open",
                ),
            ]
            conflicts = [
                ConflictItem(
                    conflict_id="conf_1",
                    title="高潮表现密度 vs 控量与节奏清晰度",
                    left_seat=SEAT_LABELS["player_experience"],
                    left_position="希望高潮阶段叠加多重动态特写与密集提示强化爽感冲击。",
                    right_seat=SEAT_LABELS["art_scope"],
                    right_position="控量优先，高潮阶段保持单焦点对比色切换以避免画面杂乱和返工。",
                    ai_compromise="常规期维持极简留白，仅在关键突破瞬间触发一次短促色闪+音高跃升组合反馈。",
                    pillar_rule_proposal="按主导支柱「核心玩法」优先裁决：确保操作目标始终清晰高于装饰演出。",
                    status="open",
                )
            ]

        l1.review_tickets = tickets
        l1.conflicts = conflicts
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_roundtable_completed",
            actor="圆桌评审团",
            title="四席盲审与分拣完成",
            message=f"已拆分为堆 A（单点修改 {len(tickets)} 条）与堆 B（跨部门硬冲突 {len(conflicts)} 项）。",
        )
        return l1

    def resolve_review(self, project_id: str, req: L1ResolveReviewRequest) -> L1State:
        _row, l1, _l2, _l3 = self.projects.load_all(project_id)
        ticket_map = {t.ticket_id: t for t in l1.review_tickets}
        for tid, action in req.ticket_actions.items():
            if tid in ticket_map:
                ticket_map[tid].status = action

        conflict_map = {c.conflict_id: c for c in l1.conflicts}
        for cid, decision in req.conflict_decisions.items():
            if cid not in conflict_map:
                continue
            conf = conflict_map[cid]
            mode = str(decision.get("mode") or "ai_compromise").strip()
            if mode == "left":
                chosen = conf.left_position
            elif mode == "right":
                chosen = conf.right_position
            elif mode == "pillar_rule":
                chosen = conf.pillar_rule_proposal
            elif mode == "custom":
                chosen = (
                    str(decision.get("custom_text") or "").strip()
                    or str(decision.get("chosen_resolution") or "").strip()
                    or str(decision.get("resolution") or "").strip()
                    or conf.ai_compromise
                )
            else:
                mode = "ai_compromise"
                chosen = conf.ai_compromise
            conf.status = "resolved"
            conf.resolution_mode = mode
            conf.chosen_resolution = chosen

        l1 = self.projects.save_l1(project_id, l1)
        open_conflicts = sum(1 for c in l1.conflicts if c.status == "open")
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_review_resolved",
            actor="人类导演",
            title="评审裁决已记录",
            message=f"已更新堆 A/堆 B 处理状态，当前剩余未解硬冲突 {open_conflicts} 项。",
        )
        return l1

    async def merge_skeleton(self, project_id: str) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if not l1.skeleton.modules:
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="尚无骨架可合稿，请先起草骨架 v0。")
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法重新合稿骨架。")

        open_conflicts = [c.conflict_id for c in l1.conflicts if c.status == "open"]
        if open_conflicts:
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l1",
                meaning=f"尚有 {len(open_conflicts)} 项堆 B 跨部门硬冲突未裁决，请拍板后再合稿。",
                details={"open_conflict_ids": open_conflicts},
            )

        notes = self._peek_open_notes(l1, {"review", "whiteboard", "global"})
        accepted_tickets = [t for t in l1.review_tickets if t.status == "accepted"]
        resolved_conflicts = [c for c in l1.conflicts if c.status == "resolved"]

        if row["execution_mode"] == "real":
            parsed, _meta = await self._invoke_llm(
                project_id=project_id,
                slot="architect",
                schema=_SkeletonLLMOutput,
                system_prompt=(
                    "你是游策工作台的唯一主策划。请将骨架 v0 与已采纳的堆 A 修改单、已裁决的堆 B 硬冲突、"
                    "以及未落实用户注记合稿为冻结骨架 v1。保持 module_id 唯一、2-4 个 highlight_anchors，"
                    "严禁提及任何具体引擎或代码实现。"
                ),
                user_prompt=(
                    f"项目：{row['project_name']}\n"
                    f"原骨架：{l1.skeleton.model_dump(mode='json')}\n"
                    f"采纳的堆 A 修改单：{[t.model_dump(mode='json') for t in accepted_tickets]}\n"
                    f"已裁决的堆 B 冲突：{[c.model_dump(mode='json') for c in resolved_conflicts]}\n"
                    f"用户注记：\n{self._format_notes_prompt(notes)}"
                ),
                temperature=0.3,
            )
            l1.skeleton = SkeletonDraft(
                version="v1",
                pitch_10s=parsed.pitch_10s.strip(),
                experience_beats=parsed.experience_beats,
                modules=parsed.modules,
                highlight_anchors=parsed.highlight_anchors,
                design_decisions=parsed.design_decisions,
                frozen=True,
            )
        else:
            decisions = list(l1.skeleton.design_decisions)
            for t in accepted_tickets:
                decisions.append(f"[采纳/{t.seat_label}] {t.suggestion}")
            for c in resolved_conflicts:
                decisions.append(f"[裁决/{c.title}] {c.chosen_resolution}")
            for n in notes:
                decisions.append(f"[注记/{n.scope}] {n.content}")
            l1.skeleton.version = "v1"
            l1.skeleton.design_decisions = decisions
            l1.skeleton.frozen = True

        l1.whiteboards = _build_whiteboards(
            project_name=row["project_name"],
            idea_text=row["idea_text"],
            constraints=l1.hard_constraints,
            skeleton=l1.skeleton,
        )
        self._consume_open_notes(l1, {"review", "whiteboard", "global"})
        l1.stage = "STEP3_FILL"
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_skeleton_merged",
            actor="主策划",
            title="Step 2 · 冻结骨架 v1 合稿完成",
            message="已合入全部裁决与注记，刷新 3 张 SVG 白板图并进入 Step 3 并行详设。",
        )
        return l1

    # --- Step 3: Parallel Detail Fill ---

    def _build_mock_detail_pack(self, row: dict[str, Any], l1: L1State, notes: list[UserNote]) -> DetailDesignPack:
        name = row["project_name"]
        mods = l1.skeleton.modules
        m_core = mods[0].module_id if len(mods) > 0 else "mod_core_loop"
        m_stage = mods[1].module_id if len(mods) > 1 else m_core
        m_wave = mods[2].module_id if len(mods) > 2 else m_core
        m_end = mods[3].module_id if len(mods) > 3 else m_core
        note_hint = f"（已吸纳注记：{_short_text(notes[0].content, 24)}）" if notes else ""

        sys_reqs = [
            RequirementItem(
                req_id="SYS-001",
                category="system",
                module_id=m_core,
                title="核心操作输入与状态响应",
                description=f"围绕《{name}》建立清晰单手操作闭环，每次动作后即时更新局内得分与状态槽{note_hint}。",
                acceptance_strength="hard_constraint",
                acceptance_criteria="从开局到首次有效操作反馈耗时不超过 0.3 秒，数值状态严格单调或按规则回落且无异常字符拼接。",
                asset_ids=[],
            ),
            RequirementItem(
                req_id="SYS-002",
                category="system",
                module_id=m_wave,
                title="难度节奏梯度与高潮押注",
                description=f"在 {l1.hard_constraints.session_duration} 单局内按常规期与高潮期两段推进压力，并支持风险加倍抉择。",
                acceptance_strength="hard_constraint",
                acceptance_criteria="常规期与高潮期节奏参数可明显区分，风险押注成败均给出确定奖惩结果。",
                asset_ids=[],
            ),
            RequirementItem(
                req_id="SYS-003",
                category="system",
                module_id=m_end,
                title="终局判定与一键重开",
                description="达成目标或耗尽容错后进入结算页，展示分档评价与一键重开入口。",
                acceptance_strength="hard_constraint",
                acceptance_criteria="重开后分数、状态与节奏进度全部归零恢复初始状态，无残留旧局数据。",
                asset_ids=[],
            ),
        ]
        scene_reqs = [
            RequirementItem(
                req_id="SCN-001",
                category="scene",
                module_id=m_stage,
                title="开局 3 秒焦点引导场景",
                description="首屏呈现明确主角焦点、目标标记与唯一主操作提示，首次操作后自动淡出引导。",
                acceptance_strength="hard_constraint",
                acceptance_criteria="无多余弹窗遮挡，新玩家打开即可识别操作对象并启动首局。",
                asset_ids=["svg_stage_bg"],
            ),
            RequirementItem(
                req_id="SCN-002",
                category="scene",
                module_id=m_wave,
                title="高潮阶段氛围切换场景",
                description="进入风险高潮段时，场景色调平滑切换至预警高对比色板并呈现节奏提示。",
                acceptance_strength="adjustable_target",
                acceptance_criteria="高潮视觉变化清晰可辨，且 HUD 关键文字仍保持高可读性。",
                asset_ids=["svg_stage_climax"],
            ),
        ]
        art_reqs = [
            RequirementItem(
                req_id="ART-001",
                category="art",
                module_id=m_stage,
                title="主角与互动目标矢量形象",
                description=f"按「{l1.hard_constraints.art_style_lock or '沉静暖金风格化'}」绘制轮廓鲜明的主角与互动目标矢量形象。",
                acceptance_strength="hard_constraint",
                acceptance_criteria="主体轮廓与背景形成清晰明暗对比，通过逻辑资产标识引用。",
                asset_ids=["svg_hero_core", "svg_target_node"],
            ),
            RequirementItem(
                req_id="ART-002",
                category="art",
                module_id=m_stage,
                title="HUD 状态槽与结算徽章",
                description="制作统一的生命槽、进度条、倍率标签及 3 档结算评价徽章矢量图。",
                acceptance_strength="polish_suggestion",
                acceptance_criteria="色系与沉静卡牌桌暖金深炭一致，边界清晰无裁切。",
                asset_ids=["svg_badge_rank"],
            ),
        ]
        audio_reqs = [
            RequirementItem(
                req_id="AUD-001",
                category="audio",
                module_id=m_core,
                title="核心操作与连击阶梯反馈音",
                description="为点击触发、连续成功命中与失误回落提供音色分明且不刺耳的反馈音效。",
                acceptance_strength="hard_constraint",
                acceptance_criteria="连续命中时音高逐级上扬，音频文件清晰可播放无爆音。",
                asset_ids=["wav_action_hit", "wav_combo_up"],
            ),
            RequirementItem(
                req_id="AUD-002",
                category="audio",
                module_id=m_end,
                title="高潮提醒与结算收束音",
                description="高潮节点进入时播放短促预警音，结算页根据胜负播放不同收束音效。",
                acceptance_strength="adjustable_target",
                acceptance_criteria="高潮与结算提示音辨识度清晰，总响度均衡舒适。",
                asset_ids=["wav_climax_alert", "wav_round_end"],
            ),
        ]
        copywriting = CopywritingPack(
            character_roster=[
                {"role": "引路人", "name": "掌灯者", "tone": "沉稳克制，一句话点透核心目标"},
                {"role": "挑战者", "name": "执局客", "tone": "干脆利落，胜负皆带余韵"},
            ],
            scene_dialogues=[
                {"scene": "开局", "speaker": "掌灯者", "line": f"欢迎来到《{name}》，看清焦点，落子即开局。"},
                {"scene": "高潮", "speaker": "掌灯者", "line": "盘面已热，稳守筹码还是再押一注？"},
                {"scene": "结算", "speaker": "执局客", "line": "这一手痛快，下一局我要刷新纪录。"},
            ],
            narration_briefing=f"在《{name}》的 {l1.hard_constraints.session_duration} 对局中，每一次精准操作都在重塑局势，风险与高光只在一念之间。",
            ui_hints=[
                {"key": "start_cta", "text": "开始本局"},
                {"key": "risk_prompt", "text": "高潮押注：回报翻倍，失误归零"},
                {"key": "retry_cta", "text": "再开一局"},
            ],
        )
        restatements = [
            DisciplineRestatement(
                discipline="system",
                label="程序系统理解复述",
                understanding="围绕单一核心操作闭环与两段式节奏曲线交付，所有表现资产经逻辑标识解耦加载。",
                key_risks=["高潮参数叠加时需守住数值边界与重开彻底清零。"],
            ),
            DisciplineRestatement(
                discipline="art",
                label="视觉美术理解复述",
                understanding="聚焦高对比矢量轮廓与 3 套情绪色板切换，保障主体与 HUD 始终清晰易读。",
                key_risks=["预警色板切换时避免背景抢夺操作焦点。"],
            ),
            DisciplineRestatement(
                discipline="audio",
                label="声音节奏理解复述",
                understanding="以脆爽反馈音与五声音阶连击感烘托节奏，保持克制舒适的听觉体验。",
                key_risks=["高频操作时限制叠音数量防止刺耳。"],
            ),
            DisciplineRestatement(
                discipline="narrative",
                label="叙事文案理解复述",
                understanding="用少量精炼短句完成开局定调、高潮张力提示与结算评语闭环。",
                key_risks=["避免长段文本阻塞短局快节奏。"],
            ),
        ]
        golden_sparks = [
            {"spark_id": "spark_daily_seed", "title": "每日固定挑战局", "description": "相同节奏种子生成每日可比拼的高分题面，不增加核心复杂度。"},
            {"spark_id": "spark_palette_theme", "title": "成就解锁暖玉色板", "description": "达成最高评价后解锁一套独立典雅配色供下一局选用。"},
        ]
        detail = DetailDesignPack(
            system_requirements=sys_reqs,
            scene_requirements=scene_reqs,
            art_requirements=art_reqs,
            audio_requirements=audio_reqs,
            copywriting=copywriting,
            restatements=restatements,
            golden_sparks=golden_sparks,
        )
        detail.master_plan_markdown = self._build_master_plan_markdown(
            project_name=name,
            idea_text=row["idea_text"],
            constraints=l1.hard_constraints,
            skeleton=l1.skeleton,
            detail=detail,
        )
        return detail

    async def fill_details(self, project_id: str) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if not l1.skeleton.modules:
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="尚未冻结骨架，无法展开详细设计。")
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法重新执行详设。")

        # CON-02: long-running L1 steps register a running job record for the
        # unified runtime console, and always finalize it (success or failure).
        job = self.projects.start_job(
            project_id,
            layer="l1",
            operation="详细设计展开",
            actor="详设产线",
            target=project_id,
        )
        job_ok = False
        try:
            async with self.locks.exclusive_job(
                project_id=project_id,
                layer="l1",
                operation="并行展开详细设计",
                actor="详设产线",
            ):
                try:
                    self.event_bus.emit_overview(
                        project_id,
                        self.projects.get_overview(project_id).model_dump(mode="json"),
                    )
                except Exception:
                    pass
                notes = self._peek_open_notes(l1, {"detail", "global"})
                self.event_bus.emit_stream_delta(
                    project_id, layer="l1", track="systems", label="系统规则详设", progress=0.15, detail="启动展开系统模块规则", active_actor="程序系统生产"
                )
                self.event_bus.emit_stream_delta(
                    project_id, layer="l1", track="scenes", label="场景与美术音频", progress=0.15, detail="启动展开场景绑定需求", active_actor="内容与 SVG 美术生产"
                )
                self.event_bus.emit_stream_delta(
                    project_id, layer="l1", track="copywriting", label="文案与角色名册", progress=0.1, detail="等待场景锚定", active_actor="文案主笔"
                )
                self.event_bus.emit_stream_delta(
                    project_id, layer="l1", track="restatements", label="四工种理解复述", progress=0.05, detail="等待归并", active_actor="归并引擎"
                )

                if row["execution_mode"] == "real":
                    # Step 3.1 — system rules first (authoritative WHAT baseline).
                    sys_out, sys_meta = await self._invoke_llm(
                        project_id=project_id,
                        slot="system_code",
                        schema=_SystemDetailLLMOutput,
                        system_prompt=(
                            "你是游策工作台的系统规则策划。请基于冻结骨架产出纯系统需求表（system_requirements）"
                            "、系统理解复述（system_restatement）与可执行数值常量表"
                            "（numeric_constants：[{name,value,unit}]，覆盖全部关键时长、次数、分数与判定窗口，name 用大写常量名）。"
                            "req_id 唯一，module_id 必须引用骨架中的真实模块，"
                            "acceptance_criteria 必须非空。严禁出现任何引擎名、脚本后缀或代码 API。"
                        ),
                        user_prompt=(
                            f"项目：{row['project_name']}\n"
                            f"灵感：{row['idea_text']}\n"
                            f"骨架：{l1.skeleton.model_dump(mode='json')}\n"
                            f"注记：\n{self._format_notes_prompt(notes)}"
                        ),
                        temperature=0.35,
                    )
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="systems", label="系统规则详设", progress=1.0,
                        detail=f"产出 {len(sys_out.system_requirements)} 条系统需求", active_actor="程序系统生产",
                    )
                    # Step 3.2 — scene/art/audio detail consumes system detail output.
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="scenes", label="场景与美术音频", progress=0.25,
                        detail="基于系统规则详设展开场景绑定需求", active_actor="内容与 SVG 美术生产",
                    )
                    scene_out, scene_meta = await self._invoke_llm(
                        project_id=project_id,
                        slot="content_design",
                        schema=_SceneDetailLLMOutput,
                        system_prompt=(
                            "你是游策工作台的内容、美术与音频策划。请基于冻结骨架，并严格承接已产出的系统规则详设，"
                            "产出场景/美术/音频三张纯需求表，以及美术/音频两份理解复述。"
                            "req_id 全部唯一，module_id 必须引用骨架模块，acceptance_criteria 必须非空，"
                            "资产使用逻辑 asset_ids。严禁提及任何具体引擎实现。"
                        ),
                        user_prompt=(
                            f"项目：{row['project_name']}\n"
                            f"灵感：{row['idea_text']}\n"
                            f"硬条件：{l1.hard_constraints.model_dump(mode='json')}\n"
                            f"骨架：{l1.skeleton.model_dump(mode='json')}\n"
                            "系统规则详设（已产出，必须承接并与之一致）："
                            f"{json.dumps([r.model_dump(mode='json') for r in sys_out.system_requirements], ensure_ascii=False)}\n"
                            f"系统理解复述：{sys_out.system_restatement.model_dump_json()}\n"
                            f"注记：\n{self._format_notes_prompt(notes)}"
                        ),
                        temperature=0.45,
                    )
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="scenes", label="场景与美术音频", progress=1.0,
                        detail="三张内容需求表就绪", active_actor="内容与 SVG 美术生产",
                    )
                    # Step 3.3 — copywriter reads the whole plan (skeleton + system +
                    # scene/art/audio requirements) and produces the unified copywriting pack.
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="copywriting", label="文案与角色名册", progress=0.35,
                        detail="文案主笔通读全案，统一产出角色名册、短对白、旁白简报与界面提示",
                        active_actor="文案主笔",
                    )
                    copy_out, copy_meta = await self._invoke_llm(
                        project_id=project_id,
                        slot="content_design",
                        schema=_CopywritingLLMOutput,
                        system_prompt=(
                            "你是游策工作台的文案主笔。请通读冻结骨架、系统规则详设与场景/美术/音频需求，"
                            "统一产出文案包（copywriting：character_roster、scene_dialogues、narration_briefing、ui_hints）"
                            "、冻结交互文案键表（copywriting.interaction_copy：[{key,text,context}]，key 必须是小写 snake_case，"
                            "完整覆盖全部玩家可见交互文案：开始/蓄力/未命中/点亮/回声窗口/回应/沉默/挑战回响/晋升切塔/重开等；"
                            "ui_hints 的 id 必须逐字引用 interaction_copy 的 key）与叙事理解复述（narrative_restatement）。"
                            "文案必须与既有需求口径一致，不得与系统规则冲突。"
                        ),
                        user_prompt=(
                            f"项目：{row['project_name']}\n"
                            f"灵感：{row['idea_text']}\n"
                            f"硬条件：{l1.hard_constraints.model_dump(mode='json')}\n"
                            f"骨架：{l1.skeleton.model_dump(mode='json')}\n"
                            "系统规则详设："
                            f"{json.dumps([r.model_dump(mode='json') for r in sys_out.system_requirements], ensure_ascii=False)}\n"
                            "场景/美术/音频需求："
                            f"{json.dumps([r.model_dump(mode='json') for r in [*scene_out.scene_requirements, *scene_out.art_requirements, *scene_out.audio_requirements]], ensure_ascii=False)}\n"
                            f"注记：\n{self._format_notes_prompt(notes)}"
                        ),
                        temperature=0.45,
                    )
                    for m in (sys_meta, scene_meta, copy_meta):
                        self._note_producer_meta(project_id, m)

                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="copywriting", label="文案与角色名册", progress=1.0, detail="文案包已统一归并", active_actor="文案主笔"
                    )

                    detail = DetailDesignPack(
                        system_requirements=sys_out.system_requirements,
                        scene_requirements=scene_out.scene_requirements,
                        art_requirements=scene_out.art_requirements,
                        audio_requirements=scene_out.audio_requirements,
                        copywriting=copy_out.copywriting,
                        numeric_constants=list(getattr(sys_out, "numeric_constants", None) or []),
                        restatements=[
                            sys_out.system_restatement,
                            scene_out.art_restatement,
                            scene_out.audio_restatement,
                            copy_out.narrative_restatement,
                        ],
                        golden_sparks=scene_out.golden_sparks,
                    )
                    detail.master_plan_markdown = self._build_master_plan_markdown(
                        project_name=row["project_name"],
                        idea_text=row["idea_text"],
                        constraints=l1.hard_constraints,
                        skeleton=l1.skeleton,
                        detail=detail,
                    )
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="restatements", label="四工种理解复述", progress=1.0, detail="4 份理解复述已完成", active_actor="归并引擎"
                    )
                else:
                    detail = self._build_mock_detail_pack(row, l1, notes)
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="systems", label="系统规则详设", progress=1.0, detail=f"产出 {len(detail.system_requirements)} 条系统需求", active_actor="程序系统生产"
                    )
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="scenes", label="场景与美术音频", progress=1.0, detail=f"产出场景/美术/音频共 {len(detail.scene_requirements) + len(detail.art_requirements) + len(detail.audio_requirements)} 条需求", active_actor="内容与 SVG 美术生产"
                    )
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="copywriting", label="文案与角色名册", progress=1.0, detail="角色名册、短对白与提示文案已就绪", active_actor="文案主笔"
                    )
                    self.event_bus.emit_stream_delta(
                        project_id, layer="l1", track="restatements", label="四工种理解复述", progress=1.0, detail="4 份工种理解复述已完成", active_actor="归并引擎"
                    )

                detail = self._normalize_frozen_copy_and_constants(detail)
                l1.detail_pack = detail
                self._consume_open_notes(l1, {"detail", "global"})
                l1.stage = "STEP4_AUDIT"
                l1 = self.projects.save_l1(project_id, l1)
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l1",
                    kind="l1_details_filled",
                    actor="详设产线",
                    title="Step 3 · 并行详设与归并完成",
                    message=(
                        f"已生成总策划案及 4 张纯需求表（共 {len(self._all_requirements(detail))} 条），"
                        "进入 Step 4 双轨体检。"
                    ),
                )
            job_ok = True
            return l1
        finally:
            try:
                err = sys.exc_info()[1]
                self.projects.finish_job(
                    job.job_id,
                    status="completed" if job_ok else "failed",
                    result_summary="已生成总策划案及 4 张纯需求表" if job_ok else "",
                    error="" if job_ok else (str(err) if err else "L1 详细设计展开未完成"),
                )
            except Exception:
                pass
            try:
                self.event_bus.emit_overview(
                    project_id,
                    self.projects.get_overview(project_id).model_dump(mode="json"),
                )
            except Exception:
                pass

    # --- Step 4: Dual-Track Audit (4A 0-Token Rules + 4B Independent QA) ---

    def _run_4a_rules(self, l1: L1State) -> list[AuditIssue]:
        issues: list[AuditIssue] = []
        seq = 1

        def _add(severity: Literal["blocker", "warning"], node_ref: str, msg: str, suggestion: str) -> None:
            nonlocal seq
            issues.append(
                AuditIssue(
                    issue_id=f"4a_{seq}",
                    track="4A_rules",
                    severity=severity,
                    node_ref=node_ref,
                    message=msg,
                    suggestion=suggestion,
                )
            )
            seq += 1

        # 1. Duplicate module_id check
        seen_modules: set[str] = set()
        for mod in l1.skeleton.modules:
            if mod.module_id in seen_modules:
                _add(
                    "blocker",
                    f"module:{mod.module_id}",
                    f"检测到重复模块编号：{mod.module_id}（会误导下游 L2 建图误判环路）。",
                    "请为每个模块赋予全局唯一的 module_id。",
                )
            seen_modules.add(mod.module_id)

        # 2. Highlight anchors count check (2-4)
        anchor_count = len(l1.skeleton.highlight_anchors)
        if anchor_count < 2 or anchor_count > 4:
            _add(
                "blocker",
                "skeleton:highlight_anchors",
                f"亮点锚点数量为 {anchor_count}，不符合 2-4 个的要求。",
                "请补充或精简亮点锚点至 2-4 处。",
            )

        # 3. Engine blacklist check in skeleton
        skel_texts: list[tuple[str, str]] = [
            ("skeleton:pitch_10s", l1.skeleton.pitch_10s),
        ]
        for b in l1.skeleton.experience_beats:
            skel_texts.append((f"skeleton:beat_{b.beat_index}", f"{b.stage_label} {b.player_action} {b.system_feedback} {b.emotion_goal}"))
        for mod in l1.skeleton.modules:
            skel_texts.append((f"module:{mod.module_id}", f"{mod.name} {mod.summary} {mod.interaction_contract}"))
        for anc in l1.skeleton.highlight_anchors:
            skel_texts.append((f"anchor:{anc.anchor_id}", f"{anc.title} {anc.description} {anc.player_check_hint}"))
        for idx, dec in enumerate(l1.skeleton.design_decisions):
            skel_texts.append((f"skeleton:decision_{idx + 1}", dec))

        for ref, text in skel_texts:
            hits = _find_engine_terms(text)
            if hits:
                _add(
                    "blocker",
                    ref,
                    f"骨架内容混入引擎实现黑名单词：{', '.join(hits)}。",
                    "L1 只定 What 不教 How，请清洗上述引擎实现词汇。",
                )
            ph = _find_placeholders(text)
            if ph:
                _add(
                    "blocker",
                    ref,
                    f"骨架内容含未收敛占位词：{', '.join(ph)}。",
                    "请将占位词替换为明确可执行的体验描述。",
                )

        # 4. Requirements checks
        all_reqs = self._all_requirements(l1.detail_pack)
        if not all_reqs:
            _add(
                "blocker",
                "detail:requirements",
                "四张纯需求表为空，缺少可交付需求条目。",
                "请先执行 Step 3 并行展开详细设计。",
            )

        seen_reqs: set[str] = set()
        for req in all_reqs:
            if req.req_id in seen_reqs:
                _add(
                    "blocker",
                    f"req:{req.req_id}",
                    f"检测到重复需求编号：{req.req_id}。",
                    "请确保全部 4 张需求表内的 req_id 全局唯一。",
                )
            seen_reqs.add(req.req_id)

            if req.module_id not in seen_modules:
                _add(
                    "blocker",
                    f"req:{req.req_id}",
                    f"需求 {req.req_id} 引用的模块 {req.module_id} 不存在，模块引用未闭合。",
                    "请修正为骨架中已存在的有效 module_id。",
                )

            if not req.acceptance_criteria.strip():
                _add(
                    "blocker",
                    f"req:{req.req_id}",
                    f"需求 {req.req_id} 的验收标准（acceptance_criteria）为空。",
                    "请补充客观可验证的验收条款。",
                )

            req_text = f"{req.title} {req.description} {req.acceptance_criteria}"
            hits = _find_engine_terms(req_text)
            if hits:
                _add(
                    "blocker",
                    f"req:{req.req_id}",
                    f"需求 {req.req_id} 混入引擎实现黑名单词：{', '.join(hits)}。",
                    "请清洗引擎绑定词汇，改用纯体验/规则语言描述。",
                )
            ph = _find_placeholders(req_text)
            if ph:
                _add(
                    "blocker",
                    f"req:{req.req_id}",
                    f"需求 {req.req_id} 含占位词：{', '.join(ph)}。",
                    "请将占位词替换为明确交付要求。",
                )

        # Master plan placeholder check
        mp_ph = _find_placeholders(l1.detail_pack.master_plan_markdown)
        if mp_ph:
            _add(
                "blocker",
                "detail:master_plan",
                f"总策划案正文含占位词：{', '.join(mp_ph)}。",
                "请补充明确文案并清除占位词。",
            )

        # Cross-discipline asset ownership conflict: the same logical asset_id
        # cannot simultaneously identify an SVG visual asset (art table) and a
        # WAV audio asset (audio table); otherwise L2 audio contract and L3
        # art/audio tasks collide on one manifest entry and cannot merge.
        art_asset_owners: dict[str, list[str]] = {}
        audio_asset_owners: dict[str, list[str]] = {}
        for req in l1.detail_pack.art_requirements:
            for aid in req.asset_ids:
                token = str(aid or "").strip()
                if token:
                    art_asset_owners.setdefault(token, []).append(req.req_id)
        for req in l1.detail_pack.audio_requirements:
            for aid in req.asset_ids:
                token = str(aid or "").strip()
                if token:
                    audio_asset_owners.setdefault(token, []).append(req.req_id)
        for aid in sorted(set(art_asset_owners) & set(audio_asset_owners)):
            _add(
                "blocker",
                f"asset:{aid}",
                (
                    f"资产 ID 跨工种冲突：{aid} 同时被美术需求"
                    f"（{', '.join(art_asset_owners[aid])}）与音频需求"
                    f"（{', '.join(audio_asset_owners[aid])}）声明；同一 asset_id 不能同时指向 SVG 矢量与 WAV 音频。"
                ),
                "请为美术视觉资产或音频音效分配唯一 asset_id（例如音频改用 sfx_/bgm_/vo_ 前缀的独立 ID），确保美术表与音频表资产 ID 不重叠。",
            )

        # Frozen interaction-copy registry checks
        copy_seen: set[str] = set()
        for item in l1.detail_pack.copywriting.interaction_copy or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            text = str(item.get("text") or "").strip()
            if not key or not _COPY_KEY_RE.match(key):
                _add(
                    "blocker",
                    f"copy:{key or '?'}",
                    f"交互文案键 {key or '（空）'} 格式非法，必须为小写 snake_case（如 charge_start）。",
                    "请修正 interaction_copy 的 key 为合法 snake_case，并保持全局唯一。",
                )
            if key in copy_seen:
                _add(
                    "blocker",
                    f"copy:{key}",
                    f"检测到重复交互文案键：{key}。",
                    "请合并重复键，确保冻结交互文案表内 key 全局唯一。",
                )
            copy_seen.add(key)
            if not text:
                _add(
                    "blocker",
                    f"copy:{key or '?'}",
                    f"交互文案键 {key or '（空）'} 缺少冻结文案 text。",
                    "请为每个交互文案键填写最终可展示的冻结文案。",
                )

        # Frozen numeric-constant registry checks
        const_seen: set[str] = set()
        for item in l1.detail_pack.numeric_constants or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") if item.get("value") is not None else "").strip()
            if not name or not value:
                _add(
                    "blocker",
                    f"constant:{name or '?'}",
                    f"数值常量 {name or '（空）'} 缺少 name 或 value。",
                    "请以 {name,value,unit} 形式补全冻结数值常量表。",
                )
            if name in const_seen:
                _add(
                    "blocker",
                    f"constant:{name}",
                    f"检测到重复数值常量名：{name}。",
                    "请合并重复常量，确保冻结数值常量表内 name 全局唯一。",
                )
            const_seen.add(name)

        return issues

    async def _run_4b_experience(
        self,
        *,
        project_id: str,
        row: dict[str, Any],
        l1: L1State,
    ) -> tuple[list[AuditIssue], str]:
        if row["execution_mode"] == "real":
            avoid_model_ids = sorted(self._last_producer_model_ids.get(project_id, set())) or None
            parsed, _meta = await self._invoke_llm(
                project_id=project_id,
                slot="independent_qa",
                schema=_ExperienceAuditLLMOutput,
                system_prompt=(
                    "你是游策工作台的独立模型体检官（以不同模型 ID 实现评者与作者分离）。"
                    "请核查策划案心流节奏、四工种理解复述一致性、叙事与玩法是否割裂，输出结构化体验体检结论。"
                ),
                user_prompt=(
                    f"项目：{row['project_name']}\n"
                    f"骨架：{l1.skeleton.model_dump(mode='json')}\n"
                    f"需求概览：系统{len(l1.detail_pack.system_requirements)}/场景{len(l1.detail_pack.scene_requirements)}/"
                    f"美术{len(l1.detail_pack.art_requirements)}/音频{len(l1.detail_pack.audio_requirements)}\n"
                    "四张纯需求表（必须逐条核查与骨架/复述的一致性及需求间冲突）："
                    f"{json.dumps({'system_requirements': [r.model_dump(mode='json') for r in l1.detail_pack.system_requirements], 'scene_requirements': [r.model_dump(mode='json') for r in l1.detail_pack.scene_requirements], 'art_requirements': [r.model_dump(mode='json') for r in l1.detail_pack.art_requirements], 'audio_requirements': [r.model_dump(mode='json') for r in l1.detail_pack.audio_requirements]}, ensure_ascii=False)}\n"
                    f"文案简报：{l1.detail_pack.copywriting.narration_briefing}\n"
                    f"界面文案提示：{json.dumps(l1.detail_pack.copywriting.ui_hints, ensure_ascii=False)}\n"
                    f"理解复述：{[r.model_dump(mode='json') for r in l1.detail_pack.restatements]}"
                ),
                avoid_model_ids=avoid_model_ids,
                temperature=0.2,
            )
            issues = [
                AuditIssue(
                    issue_id=f"4b_{idx}",
                    track="4B_experience",
                    severity=raw.severity,
                    node_ref=raw.node_ref.strip() or "experience",
                    message=raw.message.strip(),
                    suggestion=raw.suggestion.strip(),
                )
                for idx, raw in enumerate(parsed.issues, start=1)
            ]
            return issues, parsed.experience_summary.strip()

        issues: list[AuditIssue] = []
        seq = 1
        disciplines = {r.discipline for r in l1.detail_pack.restatements}
        missing = {"system", "art", "audio", "narrative"} - disciplines
        if missing:
            issues.append(
                AuditIssue(
                    issue_id=f"4b_{seq}",
                    track="4B_experience",
                    severity="warning",
                    node_ref="detail:restatements",
                    message=f"缺少部分工种理解复述：{', '.join(sorted(missing))}。",
                    suggestion="补充四工种各自理解复述以便下游对齐口径。",
                )
            )
            seq += 1
        if not l1.detail_pack.copywriting.narration_briefing.strip():
            issues.append(
                AuditIssue(
                    issue_id=f"4b_{seq}",
                    track="4B_experience",
                    severity="warning",
                    node_ref="detail:copywriting",
                    message="旁白简报为空，建议补写 1 句话开局氛围基调。",
                    suggestion="补充简洁旁白简报提升体验统一感。",
                )
            )
        summary = "四拍心流节奏清晰、四工种理解复述口径一致，叙事与核心玩法闭环紧密衔接。"
        if issues:
            summary = "体验主干完整，但存在若干一致性提醒建议关注。"
        return issues, summary

    async def run_audit(self, project_id: str) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无需重复体检。")

        job = self.projects.start_job(
            project_id,
            layer="l1",
            operation="双轨体检",
            actor="双轨体检官",
            target=project_id,
        )
        try:
            issues_4a = self._run_4a_rules(l1)
            issues_4b, exp_summary = await self._run_4b_experience(
                project_id=project_id,
                row=row,
                l1=l1,
            )
            combined = issues_4a + issues_4b
            passed = not any(i.severity == "blocker" and not i.waived for i in combined)

            l1.audit_report = AuditReport(
                passed=passed,
                repair_round=l1.audit_report.repair_round,
                max_repair_rounds=l1.audit_report.max_repair_rounds or 2,
                circuit_broken=l1.audit_report.circuit_broken and not passed,
                issues=combined,
                experience_summary=exp_summary,
            )
            l1.stage = "STEP5_REVIEW" if passed else "STEP4_AUDIT"
            l1 = self.projects.save_l1(project_id, l1)
            blocker_count = sum(1 for i in combined if i.severity == "blocker" and not i.waived)
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l1",
                kind="l1_audit_completed",
                actor="双轨体检官",
                title="Step 4 · 双轨体检通过" if passed else "Step 4 · 体检发现阻断问题",
                message=(
                    f"4A 硬规则与 4B 体验体检通过（提醒 {len(combined)} 项），已进入 Step 5 导演终审。"
                    if passed
                    else f"检出 {blocker_count} 项阻断问题，请执行定向修补或人工裁决。"
                ),
            )
        except Exception as exc:
            try:
                self.projects.finish_job(job.job_id, status="failed", error=str(exc))
            except Exception:
                pass
            raise
        try:
            self.projects.finish_job(
                job.job_id,
                status="completed",
                result_summary=(
                    f"双轨体检通过（提醒 {len(combined)} 项）" if passed else f"检出 {blocker_count} 项阻断问题"
                ),
            )
        except Exception:
            pass
        return l1

    def _apply_bidirectional_repair(self, l1: L1State) -> None:
        """Bidirectional cleaning & deterministic repair across BOTH skeleton and requirement tables."""
        # 1. Clean skeleton text & deduplicate module_ids
        l1.skeleton.pitch_10s = _clean_text(l1.skeleton.pitch_10s)
        for beat in l1.skeleton.experience_beats:
            beat.stage_label = _clean_text(beat.stage_label)
            beat.player_action = _clean_text(beat.player_action)
            beat.system_feedback = _clean_text(beat.system_feedback)
            beat.emotion_goal = _clean_text(beat.emotion_goal)

        seen_mods: set[str] = set()
        for idx, mod in enumerate(l1.skeleton.modules, start=1):
            base_id = mod.module_id.strip() or f"mod_{idx}"
            candidate = base_id
            suffix = 2
            while candidate in seen_mods:
                candidate = f"{base_id}_{suffix}"
                suffix += 1
            mod.module_id = candidate
            seen_mods.add(candidate)
            mod.name = _clean_text(mod.name)
            mod.summary = _clean_text(mod.summary)
            mod.interaction_contract = _clean_text(mod.interaction_contract)

        for anc in l1.skeleton.highlight_anchors:
            anc.title = _clean_text(anc.title)
            anc.description = _clean_text(anc.description)
            anc.player_check_hint = _clean_text(anc.player_check_hint)

        l1.skeleton.design_decisions = [_clean_text(d) for d in l1.skeleton.design_decisions]

        # Enforce 2-4 highlight anchors
        valid_mod_ids = [m.module_id for m in l1.skeleton.modules]
        fallback_mod = valid_mod_ids[0] if valid_mod_ids else "mod_core_loop"
        if len(l1.skeleton.highlight_anchors) > 4:
            l1.skeleton.highlight_anchors = l1.skeleton.highlight_anchors[:4]
        while len(l1.skeleton.highlight_anchors) < 2:
            if len(l1.skeleton.highlight_anchors) == 0:
                l1.skeleton.highlight_anchors.append(
                    HighlightAnchor(
                        anchor_id="anchor_core_loop",
                        title="核心操作闭环手感",
                        kind="core_loop",
                        description="检验玩家开局即可理解并完成核心正向循环。",
                        related_module_ids=[fallback_mod],
                        player_check_hint="前 30 秒能否清晰完成一次完整操作？",
                    )
                )
            else:
                l1.skeleton.highlight_anchors.append(
                    HighlightAnchor(
                        anchor_id="anchor_visual_tone",
                        title="主视觉风格定调",
                        kind="visual_tone",
                        description="检验整体视觉对比度与核心要素辨识度。",
                        related_module_ids=[valid_mod_ids[1] if len(valid_mod_ids) > 1 else fallback_mod],
                        player_check_hint="画面是否一眼分清主角、目标与风险提示？",
                    )
                )

        # 2. Clean & deduplicate ALL 4 requirement tables
        seen_reqs: set[str] = set()
        valid_mod_set = set(valid_mod_ids)
        for table in (
            l1.detail_pack.system_requirements,
            l1.detail_pack.scene_requirements,
            l1.detail_pack.art_requirements,
            l1.detail_pack.audio_requirements,
        ):
            for req in table:
                base_rid = req.req_id.strip() or f"{req.category.upper()}-AUTO"
                cand_rid = base_rid
                suffix = 2
                while cand_rid in seen_reqs:
                    cand_rid = f"{base_rid}_{suffix}"
                    suffix += 1
                req.req_id = cand_rid
                seen_reqs.add(cand_rid)

                if req.module_id not in valid_mod_set and valid_mod_ids:
                    req.module_id = fallback_mod
                req.title = _clean_text(req.title)
                req.description = _clean_text(req.description)
                req.acceptance_criteria = _clean_text(req.acceptance_criteria).strip()
                if not req.acceptance_criteria:
                    req.acceptance_criteria = f"「{req.title or req.req_id}」须真实可感知并符合冻结骨架约定。"

        # Clean copywriting & restatements
        l1.detail_pack.copywriting.narration_briefing = _clean_text(
            l1.detail_pack.copywriting.narration_briefing
        )
        for rest in l1.detail_pack.restatements:
            rest.understanding = _clean_text(rest.understanding)
            rest.key_risks = [_clean_text(k) for k in rest.key_risks]

        # Clean & rebuild master plan markdown
        l1.detail_pack.master_plan_markdown = _clean_text(l1.detail_pack.master_plan_markdown)

    def _apply_manual_edits(self, l1: L1State, edits: dict[str, str]) -> None:
        all_reqs = {r.req_id: r for r in self._all_requirements(l1.detail_pack)}
        mod_map = {m.module_id: m for m in l1.skeleton.modules}
        anchor_map = {a.anchor_id: a for a in l1.skeleton.highlight_anchors}

        for key, value in edits.items():
            if key == "pitch_10s":
                l1.skeleton.pitch_10s = value
            elif key == "master_plan_markdown":
                l1.detail_pack.master_plan_markdown = value
            elif key.startswith("req:"):
                ref = key[4:]
                if "." in ref:
                    rid, field = ref.split(".", 1)
                    if rid in all_reqs and field in ("title", "description", "acceptance_criteria", "module_id"):
                        setattr(all_reqs[rid], field, value)
                    elif rid in all_reqs and field == "asset_ids":
                        all_reqs[rid].asset_ids = [
                            item.strip()
                            for item in value.replace("，", ",").split(",")
                            if item.strip()
                        ]
                elif ref in all_reqs:
                    all_reqs[ref].description = value
            elif key.startswith("module:"):
                ref = key[7:]
                if "." in ref:
                    mid, field = ref.split(".", 1)
                    if mid in mod_map and field in ("name", "summary", "interaction_contract"):
                        setattr(mod_map[mid], field, value)
                elif ref in mod_map:
                    mod_map[ref].summary = value
            elif key.startswith("anchor:"):
                ref = key[7:]
                if "." in ref:
                    aid, field = ref.split(".", 1)
                    if aid in anchor_map and field in ("title", "description", "player_check_hint"):
                        setattr(anchor_map[aid], field, value)
                elif ref in anchor_map:
                    anchor_map[ref].description = value

    def _apply_issue_fix_output(self, l1: L1State, out: _IssueFixLLMOutput) -> None:
        if out.skeleton is not None:
            previous_version = l1.skeleton.version
            previous_frozen = l1.skeleton.frozen
            skeleton = out.skeleton.model_copy(deep=True)
            skeleton.version = previous_version
            skeleton.frozen = previous_frozen
            l1.skeleton = skeleton
        if out.narration_briefing is not None and out.narration_briefing.strip():
            l1.detail_pack.copywriting.narration_briefing = _clean_text(
                out.narration_briefing.strip()
            )
        if out.ui_hints is not None:
            l1.detail_pack.copywriting.ui_hints = [
                {str(k): _clean_text(str(v)) for k, v in item.items()}
                for item in out.ui_hints
                if isinstance(item, dict)
            ]
        if out.restatements:
            by_discipline = {
                item.discipline: item for item in l1.detail_pack.restatements
            }
            for item in out.restatements:
                by_discipline[item.discipline] = item
            order = ("system", "art", "audio", "narrative")
            merged = [by_discipline[d] for d in order if d in by_discipline]
            merged.extend(
                item for d, item in by_discipline.items() if d not in order
            )
            l1.detail_pack.restatements = merged
        if out.interaction_copy is not None:
            l1.detail_pack.copywriting.interaction_copy = [
                dict(item)
                for item in out.interaction_copy
                if isinstance(item, dict)
            ]
        if out.numeric_constants is not None:
            l1.detail_pack.numeric_constants = [
                dict(item)
                for item in out.numeric_constants
                if isinstance(item, dict)
            ]
        req_map = {r.req_id: r for r in self._all_requirements(l1.detail_pack)}
        for patch in out.requirement_updates:
            target = req_map.get(patch.req_id)
            if target is None:
                continue
            if patch.module_id is not None and patch.module_id.strip():
                target.module_id = patch.module_id.strip()
            if patch.title is not None and patch.title.strip():
                target.title = _clean_text(patch.title.strip())
            if patch.description is not None and patch.description.strip():
                target.description = _clean_text(patch.description.strip())
            if (
                patch.acceptance_criteria is not None
                and patch.acceptance_criteria.strip()
            ):
                target.acceptance_criteria = _clean_text(
                    patch.acceptance_criteria.strip()
                )
            if patch.asset_ids is not None:
                target.asset_ids = [
                    str(item).strip()
                    for item in patch.asset_ids
                    if str(item).strip()
                ]
        table_by_category = {
            "system": l1.detail_pack.system_requirements,
            "scene": l1.detail_pack.scene_requirements,
            "art": l1.detail_pack.art_requirements,
            "audio": l1.detail_pack.audio_requirements,
        }
        existing_ids = set(req_map)
        for item in out.requirement_additions:
            if not item.req_id.strip() or item.req_id in existing_ids:
                continue
            existing_ids.add(item.req_id)
            table_by_category[item.category].append(item)
        self._normalize_frozen_copy_and_constants(l1.detail_pack)

    async def repair_audit(self, project_id: str, req: L1AuditRepairRequest) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage == "FROZEN":
            raise WorkbenchError("INVALID_STATE", layer="l1", meaning="策划案已冻结，无法执行修补。")

        if req.mode == "auto_repair":
            if l1.audit_report.repair_round >= l1.audit_report.max_repair_rounds:
                l1.audit_report.circuit_broken = True
                l1.audit_report.passed = False
                self.projects.save_l1(project_id, l1)
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l1",
                    kind="l1_audit_circuit_broken",
                    actor="双轨体检官",
                    title="自动修补达到上限 · 已熔断",
                    message=(
                        f"已连续自动修补 {l1.audit_report.repair_round} 轮仍未收敛，"
                        "请人类导演定向编辑或显式豁免阻断项。"
                    ),
                )
                raise WorkbenchError(
                    "L1_AUDIT_BLOCKED",
                    layer="l1",
                    meaning=(
                        f"自动修补已达上限（{l1.audit_report.max_repair_rounds} 轮）并触发熔断，"
                        "请改为人工定向编辑或显式豁免。"
                    ),
                    action="请使用 manual_edit 定向修订节点，或使用 manual_waive 显式豁免。",
                    details={
                        "repair_round": l1.audit_report.repair_round,
                        "max_repair_rounds": l1.audit_report.max_repair_rounds,
                        "circuit_broken": True,
                    },
                )

            l1.audit_report.repair_round += 1
            self._apply_bidirectional_repair(l1)
            l1.detail_pack.master_plan_markdown = self._build_master_plan_markdown(
                project_name=row["project_name"],
                idea_text=row["idea_text"],
                constraints=l1.hard_constraints,
                skeleton=l1.skeleton,
                detail=l1.detail_pack,
            )
            issues_4a = self._run_4a_rules(l1)
            issues_4b, exp_summary = await self._run_4b_experience(
                project_id=project_id,
                row=row,
                l1=l1,
            )
            combined = issues_4a + issues_4b
            passed = not any(i.severity == "blocker" and not i.waived for i in combined)
            l1.audit_report.issues = combined
            l1.audit_report.experience_summary = exp_summary
            l1.audit_report.passed = passed
            l1.audit_report.circuit_broken = False
            l1.stage = "STEP5_REVIEW" if passed else "STEP4_AUDIT"
            l1 = self.projects.save_l1(project_id, l1)
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l1",
                kind="l1_audit_repaired",
                actor="定向修补器",
                title=f"第 {l1.audit_report.repair_round} 轮定向修补{'通过' if passed else '完成'}",
                message=(
                    "已完成骨架与需求表双向清洗及编号闭合，体检通过并进入 Step 5。"
                    if passed
                    else f"仍剩 {sum(1 for i in combined if i.severity == 'blocker' and not i.waived)} 项阻断问题。"
                ),
            )
            return l1

        if req.mode == "fix_issue":
            target_ids = list(
                dict.fromkeys(i.strip() for i in req.issue_ids if i.strip())
            )
            if not target_ids:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l1",
                    meaning="未指定要修复的体检问题，请先选择问题卡片。",
                    action="请传入 issue_ids，或重新运行双轨体检后再试。",
                )
            issue_map = {
                issue.issue_id: issue for issue in l1.audit_report.issues
            }
            missing_ids = [i for i in target_ids if i not in issue_map]
            if missing_ids:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l1",
                    meaning=(
                        f"未找到对应的体检问题：{', '.join(missing_ids)}，"
                        "体检结果可能已刷新。"
                    ),
                    action="请重新运行双轨体检后再点击一键修复。",
                    details={"missing_issue_ids": missing_ids},
                )
            targets = [issue_map[i] for i in target_ids]
            if row["execution_mode"] == "real":
                requirement_brief = [
                    {
                        "req_id": item.req_id,
                        "category": item.category,
                        "module_id": item.module_id,
                        "title": item.title,
                        "description": item.description,
                        "acceptance_criteria": item.acceptance_criteria,
                        "asset_ids": list(item.asset_ids),
                    }
                    for item in self._all_requirements(l1.detail_pack)
                ]
                out, _meta = await self._invoke_llm(
                    project_id=project_id,
                    slot="architect",
                    schema=_IssueFixLLMOutput,
                    system_prompt=(
                        "你是游策工作台的定向修复官。请严格依据体检问题的「哪里不对」与「建议怎么改」，"
                        "对 L1 策划骨架、文案简报、理解复述与需求做最小而完整的定向修订，彻底消除该问题，"
                        "同时保留未被问题涉及的既有设定（模块编号、四拍结构、亮点锚点与裁决记录）。"
                        "必须严格输出合法 JSON；禁止出现任何具体游戏引擎名、代码文件后缀或 API 名，"
                        "禁止 TODO、TBD、待定、占位等占位词。"
                    ),
                    user_prompt=(
                        f"项目：{row['project_name']}\n"
                        f"灵感：{row['idea_text']}\n"
                        f"待修复体检问题：{json.dumps([t.model_dump(mode='json') for t in targets], ensure_ascii=False)}\n"
                        f"当前骨架：{l1.skeleton.model_dump_json()}\n"
                        f"当前需求清单：{json.dumps(requirement_brief, ensure_ascii=False)}\n"
                        f"当前文案简报：{l1.detail_pack.copywriting.narration_briefing}\n"
                        f"当前界面文案提示：{json.dumps(l1.detail_pack.copywriting.ui_hints, ensure_ascii=False)}\n"
                        f"当前四工种复述：{json.dumps([r.model_dump(mode='json') for r in l1.detail_pack.restatements], ensure_ascii=False)}\n"
                        "请返回：summary（一句话说明改了什么）；skeleton（完整更新后的骨架，保留原有 module_id 与依赖关系、"
                        "4 拍、2-4 个亮点锚点、至少 1 条设计裁决）；narration_briefing（需要时给出完整更新后的文案简报，"
                        "无需修改可为 null）；ui_hints（需要时给出完整更新后的列表，否则 null）；restatements（需要时给出"
                        "被修改工种的完整复述列表，否则 null）；interaction_copy（需要时给出完整冻结交互文案键表，否则 null）；"
                        "numeric_constants（需要时给出完整冻结数值常量表，否则 null）；requirement_updates（只列出需要修改的需求及要改的字段，"
                        "支持 req_id、module_id、title、description、acceptance_criteria、asset_ids 字符串数组）；"
                        "requirement_additions（仅在确需新增需求时给出完整需求条目）。"
                    ),
                    temperature=0.3,
                )
                fix_summary = out.summary.strip() or "已按体检建议完成定向修订。"
                self._apply_issue_fix_output(l1, out)
            else:
                fix_summary = "已按体检建议完成定向修订（模拟模式）。"
            self._apply_bidirectional_repair(l1)
            l1.detail_pack.master_plan_markdown = self._build_master_plan_markdown(
                project_name=row["project_name"],
                idea_text=row["idea_text"],
                constraints=l1.hard_constraints,
                skeleton=l1.skeleton,
                detail=l1.detail_pack,
            )
            # Per-issue one-click repair: keep the remaining 4B issue cards
            # untouched (one issue at a time) and only re-run the deterministic
            # 4A rules to make sure the patch did not introduce mechanical errors.
            target_id_set = set(target_ids)
            remaining_4b_issues = [
                issue
                for issue in l1.audit_report.issues
                if issue.track == "4B_experience"
                and issue.issue_id not in target_id_set
            ]
            issues_4a = self._run_4a_rules(l1)
            combined = issues_4a + remaining_4b_issues
            passed = not any(
                issue.severity == "blocker" and not issue.waived
                for issue in combined
            )
            l1.audit_report = AuditReport(
                passed=passed,
                repair_round=l1.audit_report.repair_round,
                max_repair_rounds=l1.audit_report.max_repair_rounds or 2,
                circuit_broken=l1.audit_report.circuit_broken and not passed,
                issues=combined,
                experience_summary=l1.audit_report.experience_summary,
            )
            l1.stage = "STEP5_REVIEW" if passed else "STEP4_AUDIT"
            l1 = self.projects.save_l1(project_id, l1)
            remaining_blockers = sum(
                1
                for issue in combined
                if issue.severity == "blocker" and not issue.waived
            )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l1",
                kind="l1_audit_issue_fixed",
                actor="定向修复官",
                title=f"已按体检建议修复 {len(targets)} 项问题",
                message=(
                    f"{fix_summary} 双轨体检通过。"
                    if passed
                    else f"{fix_summary} 仍有 {remaining_blockers} 项阻断问题待处理。"
                ),
                payload={
                    "issue_ids": target_ids,
                    "summary": fix_summary,
                    "remaining_blockers": remaining_blockers,
                    "passed": passed,
                },
            )
            return l1

        if req.mode == "manual_waive":
            waive_set = set(req.waive_issue_ids)
            for issue in l1.audit_report.issues:
                if issue.issue_id in waive_set:
                    issue.waived = True
            passed = not any(i.severity == "blocker" and not i.waived for i in l1.audit_report.issues)
            l1.audit_report.passed = passed
            if passed:
                l1.audit_report.circuit_broken = False
                l1.stage = "STEP5_REVIEW"
            l1 = self.projects.save_l1(project_id, l1)
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l1",
                kind="l1_audit_waived",
                actor="人类导演",
                title="已记录人工豁免",
                message=f"已豁免 {len(waive_set)} 项问题，当前体检{'通过' if passed else '仍有阻断'}。",
            )
            return l1

        # manual_edit
        self._apply_manual_edits(l1, req.manual_edits)
        issues_4a = self._run_4a_rules(l1)
        issues_4b, exp_summary = await self._run_4b_experience(
            project_id=project_id,
            row=row,
            l1=l1,
        )
        combined = issues_4a + issues_4b
        passed = not any(i.severity == "blocker" and not i.waived for i in combined)
        l1.audit_report.issues = combined
        l1.audit_report.experience_summary = exp_summary
        l1.audit_report.passed = passed
        if passed:
            l1.audit_report.circuit_broken = False
            l1.stage = "STEP5_REVIEW"
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_audit_manual_edited",
            actor="人类导演",
            title="已应用人工定向修订并重检",
            message=f"更新 {len(req.manual_edits)} 项字段，体检{'通过' if passed else '仍有阻断'}。",
        )
        return l1

    # --- Step 5: Immutable Freeze & Controlled Revision ---

    def _write_immutable_snapshot(
        self,
        *,
        project_id: str,
        spec_version: str,
        signed_by: str,
        signed_at: str,
        l1: L1State,
        enabled_golden_sparks: list[str],
        revision_record: ControlledRevisionRecord | None = None,
    ) -> tuple[str, str]:
        parent = self.settings.specs_dir / project_id
        parent.mkdir(parents=True, exist_ok=True)
        snap_dir = parent / f"v{spec_version}"
        if snap_dir.exists():
            # REV-03: never overwrite an existing snapshot; a leftover target
            # directory would be an orphan and must not be silently reused.
            raise WorkbenchError(
                "STATE_CONFLICT",
                layer="l1",
                meaning=f"目标版本 v{spec_version} 的快照目录已存在，拒绝覆盖或复用孤儿快照。",
                details={"spec_version": spec_version, "snapshot_dir": str(snap_dir)},
            )

        # Write into a private staging directory and rename at the very end, so
        # a failed write never leaves a half-built snapshot at the final path.
        staging = parent / f".v{spec_version}.tmp-{uuid.uuid4().hex[:8]}"
        try:
            staging.mkdir(parents=True, exist_ok=False)
            (staging / "master_plan.md").write_text(
                l1.detail_pack.master_plan_markdown,
                encoding="utf-8",
                newline="\n",
            )
            requirements_payload = {
                "system_requirements": [r.model_dump(mode="json") for r in l1.detail_pack.system_requirements],
                "scene_requirements": [r.model_dump(mode="json") for r in l1.detail_pack.scene_requirements],
                "art_requirements": [r.model_dump(mode="json") for r in l1.detail_pack.art_requirements],
                "audio_requirements": [r.model_dump(mode="json") for r in l1.detail_pack.audio_requirements],
                "numeric_constants": [dict(x) for x in l1.detail_pack.numeric_constants],
            }
            (staging / "requirements.json").write_text(
                json.dumps(requirements_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            (staging / "highlight_anchors.json").write_text(
                json.dumps([a.model_dump(mode="json") for a in l1.skeleton.highlight_anchors], ensure_ascii=False, indent=2)
                + "\n",
                encoding="utf-8",
                newline="\n",
            )
            (staging / "copywriting.json").write_text(
                json.dumps(l1.detail_pack.copywriting.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            (staging / "skeleton.json").write_text(
                json.dumps(l1.skeleton.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            files = [
                "copywriting.json",
                "highlight_anchors.json",
                "master_plan.md",
                "requirements.json",
                "skeleton.json",
            ]
            if revision_record is not None:
                # REV-01: the immutable snapshot itself carries the verbatim
                # human requirement, case id, authorizer and timestamp.
                (staging / "revision.json").write_text(
                    json.dumps(revision_record.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
                files.append("revision.json")
            files.sort()

            canonical_sha256 = compute_canonical_sha256(staging)
            manifest: dict[str, Any] = {
                "project_id": project_id,
                "spec_version": spec_version,
                "canonical_sha256": canonical_sha256,
                "signed_by": signed_by,
                "signed_at": signed_at,
                "enabled_golden_sparks": enabled_golden_sparks,
                "files": files,
            }
            if revision_record is not None:
                manifest.update(
                    {
                        "adjudication_case_id": revision_record.adjudication_case_id,
                        "base_spec_version": revision_record.base_spec_version,
                        "raw_requirement": revision_record.raw_requirement,
                        "revision_requirement": revision_record.revision_requirement,
                        "authorized_by": revision_record.authorized_by,
                        "applied_at": revision_record.applied_at,
                        "revision": revision_record.model_dump(mode="json"),
                    }
                )
            (staging / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            staging.rename(snap_dir)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return str(snap_dir.resolve()), canonical_sha256

    def freeze_bundle(self, project_id: str, req: L1FreezeRequest) -> L1State:
        _row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage != "STEP5_REVIEW":
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l1",
                meaning="仅在 Step 5 导演终审阶段允许签字冻结策划包。",
                details={"current_stage": l1.stage},
            )
        if not l1.audit_report.passed:
            raise WorkbenchError(
                "L1_AUDIT_BLOCKED",
                layer="l1",
                meaning="写后双轨体检尚未通过，禁止签字冻结策划包。",
            )

        spec_version = "1.0.0"
        signed_at = utc_now_iso()
        snap_dir, canonical_sha = self._write_immutable_snapshot(
            project_id=project_id,
            spec_version=spec_version,
            signed_by=req.director_name.strip(),
            signed_at=signed_at,
            l1=l1,
            enabled_golden_sparks=list(req.enabled_golden_sparks),
        )
        bundle = FrozenPlanBundle(
            project_id=project_id,
            spec_version=spec_version,
            canonical_sha256=canonical_sha,
            signed_by=req.director_name.strip(),
            signed_at=signed_at,
            snapshot_dir=snap_dir,
            hard_constraints=l1.hard_constraints.model_copy(deep=True),
            pitch_10s=l1.skeleton.pitch_10s,
            master_plan_markdown=l1.detail_pack.master_plan_markdown,
            experience_beats=[b.model_copy(deep=True) for b in l1.skeleton.experience_beats],
            modules=[m.model_copy(deep=True) for m in l1.skeleton.modules],
            highlight_anchors=[a.model_copy(deep=True) for a in l1.skeleton.highlight_anchors],
            system_requirements=[r.model_copy(deep=True) for r in l1.detail_pack.system_requirements],
            scene_requirements=[r.model_copy(deep=True) for r in l1.detail_pack.scene_requirements],
            art_requirements=[r.model_copy(deep=True) for r in l1.detail_pack.art_requirements],
            audio_requirements=[r.model_copy(deep=True) for r in l1.detail_pack.audio_requirements],
            copywriting=l1.detail_pack.copywriting.model_copy(deep=True),
            numeric_constants=[dict(x) for x in l1.detail_pack.numeric_constants],
            restatements=[r.model_copy(deep=True) for r in l1.detail_pack.restatements],
            design_decisions=list(l1.skeleton.design_decisions),
            enabled_golden_sparks=list(req.enabled_golden_sparks),
        )
        l1.revision_history.append(
            {
                "revision_id": f"rev_{spec_version}",
                "spec_version": spec_version,
                "base_spec_version": "",
                "adjudication_case_id": "",
                "summary": "导演终审签字首次冻结策划包",
                "raw_requirement": "",
                "revision_requirement": "",
                "revision_summary": "",
                "affected_req_ids": "",
                "changed_req_ids": "",
                "changed_fields": "",
                "canonical_sha256": canonical_sha,
                "signed_by": req.director_name.strip(),
                "authorized_by": req.director_name.strip(),
                "signed_at": signed_at,
                "applied_at": signed_at,
                "model_note": "",
            }
        )
        bundle.revision_history = [dict(entry) for entry in l1.revision_history]
        l1.frozen_bundle = bundle
        l1.stage = "FROZEN"
        l1 = self.projects.save_l1(project_id, l1)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_bundle_frozen",
            actor=req.director_name.strip(),
            title=f"Step 5 · 策划包已冻结 v{spec_version}",
            message=f"已生成不可变快照并计算规范化 SHA-256：{canonical_sha[:16]}…",
            payload={"spec_version": spec_version, "canonical_sha256": canonical_sha},
        )
        return l1

    async def apply_controlled_revision(self, project_id: str, req: L1ApplyRevisionRequest) -> L1State:
        row, l1, _l2, _l3 = self.projects.load_all(project_id)
        if l1.stage != "FROZEN" or l1.frozen_bundle is None:
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l1",
                meaning="仅已冻结的策划包支持接收 L2 受控改案单升版。",
            )

        # ---------------- REV-01: authoritative human requirement ----------------
        case_id = req.adjudication_case_id.strip()
        if not case_id:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l1",
                meaning="受控改案单缺少裁决案件编号，无法追溯人工原始要求。",
            )
        # The human's ruled requirement is authoritative.  Prefer the explicit
        # raw_requirement field; revision_requirement / revision_summary are
        # legacy aliases.  It is NEVER cleaned, shortened or rewritten.
        raw_requirement = (
            req.raw_requirement
            if req.raw_requirement.strip()
            else (req.revision_requirement if req.revision_requirement.strip() else req.revision_summary)
        )
        if not raw_requirement.strip():
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l1",
                meaning="受控改案单缺少人类原始修订要求，禁止由模型代为拟写或总结。",
            )
        actor = req.director_name.strip() or "人类导演"
        affected_set = {rid.strip() for rid in req.affected_req_ids if rid and rid.strip()}
        affected_sorted = sorted(affected_set)
        if not affected_sorted:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l1",
                meaning="定向修订必须明确受理的 affected_req_ids，拒绝无范围的整体改写。",
                details={"adjudication_case_id": case_id},
            )

        # ---------------- REV-03: idempotent replay of the same order ----------
        for entry in l1.revision_history:
            if str(entry.get("adjudication_case_id", "")) != case_id:
                continue
            prior_raw = (
                entry.get("raw_requirement")
                or entry.get("revision_requirement")
                or entry.get("revision_summary")
                or entry.get("summary")
                or ""
            )
            prior_affected = sorted(
                x.strip() for x in str(entry.get("affected_req_ids", "")).split(",") if x.strip()
            )
            if prior_raw == raw_requirement and prior_affected == affected_sorted:
                # Already applied: return the current frozen version unchanged,
                # never invoke the model or bump the version a second time.
                return l1
            raise WorkbenchError(
                "IDEMPOTENCY_CONFLICT",
                layer="l1",
                meaning="同一裁决案件编号已用于不同修订要求或不同影响范围，拒绝覆盖既有版本。",
                details={"adjudication_case_id": case_id},
            )

        current_ver = l1.frozen_bundle.spec_version
        base_ver = req.base_spec_version.strip() or current_ver
        if base_ver.lstrip("vV") != current_ver.lstrip("vV"):
            raise WorkbenchError(
                "STATE_CONFLICT",
                layer="l1",
                meaning=f"改案单基于旧版本 {base_ver}，当前冻结版本为 {current_ver}，请基于最新版本重新提交。",
                details={"base_spec_version": base_ver, "current_spec_version": current_ver},
            )

        # ---------------- REV-02: human asks for out-of-scope structure --------
        structural_label = _revision_structural_intent(raw_requirement)
        if structural_label:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l1",
                meaning=(
                    f"该人工诉求涉及「{structural_label}」，超出定向修订范围（仅允许在受影响需求内修改标题、描述、验收标准）。"
                    "需要重新规划，原冻结版本保持不变，请走结构重排或新裁决流程。"
                ),
                details={
                    "adjudication_case_id": case_id,
                    "reason": "out_of_scope_structure",
                    "intent": structural_label,
                    "spec_version": current_ver,
                },
            )

        all_reqs = self._all_requirements(l1.detail_pack)
        req_by_id = {r.req_id: r for r in all_reqs}
        unknown = [rid for rid in affected_sorted if rid not in req_by_id]
        if unknown:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l1",
                meaning="受影响需求编号不存在于当前冻结包中，拒绝越界修改。",
                details={"adjudication_case_id": case_id, "unknown_req_ids": unknown},
            )

        new_version = _bump_minor_version(current_ver)
        target_snap_dir = self.settings.specs_dir / project_id / f"v{new_version}"
        if target_snap_dir.exists():
            raise WorkbenchError(
                "STATE_CONFLICT",
                layer="l1",
                meaning=f"目标版本 v{new_version} 的快照目录已存在，拒绝覆盖或复用历史/孤儿快照。",
                details={"spec_version": new_version},
            )

        # Work on a deep copy; the persisted/original L1 state stays untouched
        # until the new snapshot and state are both successfully written.
        work = l1.model_copy(deep=True)
        assert work.frozen_bundle is not None
        work_by_id = {r.req_id: r for r in self._all_requirements(work.detail_pack)}
        affected_items = [work_by_id[rid] for rid in affected_sorted]
        allowed_fields = ("title", "description", "acceptance_criteria")
        model_note_raw = ""

        if row["execution_mode"] == "real":
            parsed, _meta = await self._invoke_llm(
                project_id=project_id,
                slot="architect",
                schema=_RevisionLLMOutput,
                system_prompt=(
                    "你是游策工作台主策划，正在执行 L2 紧急裁决受控改案单升版。"
                    "人类在裁决中拍板的原始修订要求拥有最高权威，必须逐字遵循其意图，"
                    "不得总结、弱化、截断或改写该要求。"
                    "请仅针对 affected_req_ids 内需求更新 title、description、acceptance_criteria，"
                    "保持 req_id、module_id、category、asset_ids 等所有结构与归属字段不变，"
                    "严禁引入任何引擎实现黑名单词。"
                    "若该要求需要新增/删除需求、改变模块结构、资产归属、需求编号或切片划分，"
                    "则不要输出任何需求补丁，并在 revision_decision_note 中注明需要重新规划。"
                ),
                user_prompt=(
                    f"项目：{row['project_name']}\n"
                    f"裁决案件：{case_id}\n"
                    f"基础版本：{base_ver} -> 新版本：{new_version}\n"
                    "人类原始修订要求（权威、必须完整遵循，不得改写/弱化/截断）：\n"
                    f"<<<RAW_REQUIREMENT\n{raw_requirement}\nRAW_REQUIREMENT>>>\n"
                    f"允许受理的受影响需求编号（仅限这些）：{affected_sorted}\n"
                    f"受影响需求现状：{[r.model_dump(mode='json') for r in affected_items]}"
                ),
                temperature=0.25,
            )
            model_note_raw = parsed.revision_decision_note.strip()
            if "重新规划" in model_note_raw or "重新切片" in model_note_raw:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l1",
                    meaning=(
                        "模型执行改案时判定该诉求需要重新规划（涉及需求增删、模块结构、资产归属、编号或切片划分），"
                        "超出定向修订范围，已拒绝生成新版本。"
                    ),
                    details={"adjudication_case_id": case_id, "reason": "out_of_scope_structure"},
                    retryable=False,
                )
            seen_patch_ids: set[str] = set()
            updated_map: dict[str, _RevisionRequirementPatch] = {}
            for patch in parsed.updated_requirements:
                pid = patch.req_id.strip()
                if pid not in affected_set:
                    raise WorkbenchError(
                        "VALIDATION_ERROR",
                        layer="l1",
                        meaning="模型返回的修订结果越界：包含不在本次受理 affected_req_ids 内的需求编号。",
                        details={
                            "adjudication_case_id": case_id,
                            "reason": "model_out_of_scope_req",
                            "out_of_scope_req_ids": [pid],
                            "affected_req_ids": affected_sorted,
                        },
                        retryable=True,
                    )
                if pid in seen_patch_ids:
                    raise WorkbenchError(
                        "MODEL_FORMAT_INVALID",
                        layer="l1",
                        meaning=f"模型返回了重复的需求补丁：{pid}。",
                        details={"adjudication_case_id": case_id, "req_id": pid},
                    )
                seen_patch_ids.add(pid)
                extra = patch.model_extra or {}
                if extra:
                    raise WorkbenchError(
                        "VALIDATION_ERROR",
                        layer="l1",
                        meaning=(
                            "模型返回的修订结果包含越界字段："
                            f"{sorted(extra.keys())}；定向修订只允许 title/description/acceptance_criteria。"
                        ),
                        details={
                            "adjudication_case_id": case_id,
                            "reason": "model_out_of_scope_field",
                            "out_of_scope_fields": sorted(extra.keys()),
                            "req_id": pid,
                        },
                        retryable=True,
                    )
                if patch.title is None and patch.description is None and patch.acceptance_criteria is None:
                    raise WorkbenchError(
                        "MODEL_FORMAT_INVALID",
                        layer="l1",
                        meaning="模型返回的需求补丁未提供任何允许字段（title/description/acceptance_criteria）。",
                        details={"adjudication_case_id": case_id, "req_id": pid},
                    )
                updated_map[pid] = patch
            for rid in affected_sorted:
                patch = updated_map.get(rid)
                if patch is None:
                    continue
                target = work_by_id[rid]
                for fld in allowed_fields:
                    value = getattr(patch, fld)
                    if value is None:
                        continue
                    cleaned = _clean_text(value)
                    if not cleaned.strip():
                        raise WorkbenchError(
                            "VALIDATION_ERROR",
                            layer="l1",
                            meaning=f"模型将需求 {rid} 的 {fld} 改写为空，拒绝写入空白内容。",
                            details={"adjudication_case_id": case_id, "req_id": rid, "field": fld},
                            retryable=True,
                        )
                    setattr(target, fld, cleaned)
        else:
            rev_text = _clean_text(raw_requirement.strip())
            for item in affected_items:
                tag = f"【v{new_version} 受控改案：{rev_text}】"
                if tag not in item.description:
                    item.description = f"{item.description} {tag}".strip()

        # ---------------- REV-03: real effective change required ----------------
        changes: list[dict[str, str]] = []
        changed_req_ids: list[str] = []
        changed_fields: list[str] = []
        for rid in affected_sorted:
            before = req_by_id[rid]
            after = work_by_id[rid]
            rid_changed = False
            for fld in allowed_fields:
                old_val = getattr(before, fld)
                new_val = getattr(after, fld)
                if old_val != new_val:
                    rid_changed = True
                    changes.append(
                        {
                            "req_id": rid,
                            "field": fld,
                            "old": old_val,
                            "new": new_val,
                        }
                    )
                    if fld not in changed_fields:
                        changed_fields.append(fld)
            if rid_changed:
                changed_req_ids.append(rid)
        if not changes:
            # No effective change: do not bump the version, do not write a
            # snapshot, do not mutate state.  Return the original version.
            return l1

        decision_entry = f"[v{new_version} 受控改案/{case_id}] 人类原始修订要求：{_clean_text(raw_requirement)}"
        if model_note_raw:
            decision_entry += f"（模型执行说明：{_short_text(_clean_text(model_note_raw), 200)}）"
        if work.skeleton.design_decisions and work.skeleton.design_decisions[-1] == decision_entry:
            pass
        else:
            work.skeleton.design_decisions.append(decision_entry)
        work.detail_pack.master_plan_markdown = self._build_master_plan_markdown(
            project_name=row["project_name"],
            idea_text=row["idea_text"],
            constraints=work.hard_constraints,
            skeleton=work.skeleton,
            detail=work.detail_pack,
        )

        # Ensure revised bundle still passes 4A deterministic hard rules
        issues_4a = self._run_4a_rules(work)
        blockers_4a = [i for i in issues_4a if i.severity == "blocker"]
        if blockers_4a:
            raise WorkbenchError(
                "L1_AUDIT_BLOCKED",
                layer="l1",
                meaning="受控改案后未通过 4A 硬规则检查，已拒绝生成新快照。",
                details={"issues": [i.model_dump(mode="json") for i in blockers_4a]},
            )

        signed_at = utc_now_iso()
        revision_id = f"rev_{new_version}"
        record = ControlledRevisionRecord(
            revision_id=revision_id,
            adjudication_case_id=case_id,
            base_spec_version=current_ver,
            spec_version=new_version,
            raw_requirement=raw_requirement,
            revision_requirement=raw_requirement,
            revision_summary=raw_requirement,
            summary=raw_requirement,
            affected_req_ids=affected_sorted,
            changed_req_ids=changed_req_ids,
            changed_fields=changed_fields,
            changes=changes,
            model_note=model_note_raw,
            authorized_by=actor,
            applied_at=signed_at,
        )

        snap_dir = self.settings.specs_dir / project_id / f"v{new_version}"
        existed_before = snap_dir.exists()
        try:
            written_dir, canonical_sha = self._write_immutable_snapshot(
                project_id=project_id,
                spec_version=new_version,
                signed_by=actor,
                signed_at=signed_at,
                l1=work,
                enabled_golden_sparks=list(l1.frozen_bundle.enabled_golden_sparks),
                revision_record=record,
            )
            history_entry: dict[str, str] = {
                "revision_id": revision_id,
                "spec_version": new_version,
                "base_spec_version": current_ver,
                "adjudication_case_id": case_id,
                "summary": raw_requirement,
                # REV-01: verbatim human requirement under every adopted alias.
                "raw_requirement": raw_requirement,
                "revision_requirement": raw_requirement,
                "revision_summary": raw_requirement,
                "affected_req_ids": ",".join(affected_sorted),
                "changed_req_ids": ",".join(changed_req_ids),
                "changed_fields": ",".join(changed_fields),
                "canonical_sha256": canonical_sha,
                "signed_by": actor,
                "authorized_by": actor,
                "signed_at": signed_at,
                "applied_at": signed_at,
                "model_note": model_note_raw,
            }
            history = work.revision_history + [history_entry]
            work.frozen_bundle = FrozenPlanBundle(
                project_id=project_id,
                spec_version=new_version,
                canonical_sha256=canonical_sha,
                signed_by=actor,
                signed_at=signed_at,
                snapshot_dir=written_dir,
                hard_constraints=work.hard_constraints.model_copy(deep=True),
                pitch_10s=work.skeleton.pitch_10s,
                master_plan_markdown=work.detail_pack.master_plan_markdown,
                experience_beats=[b.model_copy(deep=True) for b in work.skeleton.experience_beats],
                modules=[m.model_copy(deep=True) for m in work.skeleton.modules],
                highlight_anchors=[a.model_copy(deep=True) for a in work.skeleton.highlight_anchors],
                system_requirements=[r.model_copy(deep=True) for r in work.detail_pack.system_requirements],
                scene_requirements=[r.model_copy(deep=True) for r in work.detail_pack.scene_requirements],
                art_requirements=[r.model_copy(deep=True) for r in work.detail_pack.art_requirements],
                audio_requirements=[r.model_copy(deep=True) for r in work.detail_pack.audio_requirements],
                copywriting=work.detail_pack.copywriting.model_copy(deep=True),
                numeric_constants=[dict(x) for x in work.detail_pack.numeric_constants],
                restatements=[r.model_copy(deep=True) for r in work.detail_pack.restatements],
                design_decisions=list(work.skeleton.design_decisions),
                enabled_golden_sparks=list(l1.frozen_bundle.enabled_golden_sparks),
                revision_record=record,
                revision_history=[dict(e) for e in history],
            )
            work.revision_history = history
            work.revisions.append(record)
            work.stage = "FROZEN"
            saved = self.projects.save_l1(project_id, work)
        except Exception:
            # REV-03: a failed revision must not leave a new version or orphan
            # snapshot behind; the original frozen version stays authoritative.
            if not existed_before and snap_dir.exists():
                shutil.rmtree(snap_dir, ignore_errors=True)
            raise
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l1",
            kind="l1_controlled_revision_applied",
            actor=actor,
            title=f"策划包已受控升版 v{new_version}",
            message=f"源于裁决案件 {case_id}，影响 {len(affected_sorted)} 条需求，新快照 {canonical_sha[:16]}…",
            payload={
                "spec_version": new_version,
                "base_spec_version": current_ver,
                "canonical_sha256": canonical_sha,
                "revision_id": revision_id,
                "adjudication_case_id": case_id,
                "raw_requirement": raw_requirement,
                "authorized_by": actor,
            },
        )
        return saved

"""Operator-approved first-round release inputs, separate from L2's plan."""

from __future__ import annotations

import copy
from typing import Annotated, Any, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from se_contracts.hashing import stable_json_sha256
from se_contracts.limits import (
    MAX_BROWSER_CASE_STEPS,
    MAX_BROWSER_STEP_REPEAT,
    MAX_BROWSER_STEP_WAIT_MS,
)

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
GitObject = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Name = Annotated[str, Field(min_length=1, max_length=128)]
Selector = Annotated[str, Field(min_length=1, max_length=512)]

#: 自动派生发布合同的来源标记（与 total_merger._AUTO_RELEASE_CONTRACT_SOURCE
#: 保持同一字符串；此处定义供发布合同侧做仅限自动派生合同的版本化兼容）。
AUTO_RELEASE_CONTRACT_SOURCE = "auto_derived_from_approved_plan"

#: 自动派生 HTML 浏览器用例的历史版本快照：
#: - ``auto_html_cases_default_single_click_v1``：Wave1 之前所有自动派生
#:   HTML 合同统一写入的 ``default_html_cases()``（playing→won 单步点击）。
#: 兼容只接受这份冻结的确定性历史派生结果；运营/人工合同或任意其它内容差异
#: 一律不放行（见 ``ReleaseContract.binding_matches``）。
_AUTO_HTML_CASES_LEGACY_PROFILES: Dict[str, Any] = {
    "auto_html_cases_default_single_click_v1": [
        {
            "id": "real-entry-outcome",
            "steps": [
                {
                    "id": "click-game-start",
                    "click": "[data-testid=\"game-start\"]",
                    "selector": "[data-testid=\"game-state\"]",
                    "attribute": "data-game-state",
                    "before": "playing",
                    "after": "won",
                    "outcome": "win",
                }
            ],
        }
    ],
}
#: 自动派生合同在多步入口用例升级（终局集合 after_any + 有界等待
#: wait_before_ms/wait_ms 默认节奏）前的字段集合：仅用于自动派生合同的
#: 冻结回执兼容；运营/人工显式合同永不进入该兼容分支。
_AUTO_HTML_STEP_TIMING_TERMINAL_FIELDS = ("after_any", "wait_before_ms", "wait_ms")
_AUTO_HTML_CASES_PRE_TIMING_TERMINAL_PROFILE = "auto_html_cases_pre_timing_terminal_v1"
_HTML_ENTRY_ENGINES = frozenset({"html5-web", "web-canvas-ts"})


def _strip_auto_html_timing_terminal_fields(html_cases: Any) -> tuple[Any, bool]:
    """Reconstruct pre-upgrade auto-derived html_cases for receipt compatibility."""
    if not isinstance(html_cases, list):
        return html_cases, False
    stripped = copy.deepcopy(html_cases)
    changed = False
    for case in stripped:
        if not isinstance(case, dict):
            continue
        for step in case.get("steps") or []:
            if not isinstance(step, dict):
                continue
            for field in _AUTO_HTML_STEP_TIMING_TERMINAL_FIELDS:
                if field in step:
                    step.pop(field, None)
                    changed = True
    return stripped, changed

#: 浏览器入口步骤的通用上限统一登记在 ``se_contracts/limits.py``（W0 独占文件），
#: 本模块仅引用共享命名常量，避免多处硬编码漂移。原 12 步上限无法表达「开始 +
#: 重复输入 N 次」等多步玩法，故放宽到以下上限并用 repeat 表达重复动作。


class BrowserStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Name
    click: Selector | None = Field(
        default=None, exclude_if=lambda value: value is None)
    key: Selector | None = Field(
        default=None, exclude_if=lambda value: value is None)
    selector: Selector
    attribute: Selector | None = None
    before: str
    after: str
    repeat: int = Field(
        default=1, ge=1, le=MAX_BROWSER_STEP_REPEAT,
        exclude_if=lambda value: value == 1)
    wait_ms: int = Field(
        default=0, ge=0, le=MAX_BROWSER_STEP_WAIT_MS,
        exclude_if=lambda value: value == 0)
    wait_before_ms: int = Field(
        default=0, ge=0, le=MAX_BROWSER_STEP_WAIT_MS,
        exclude_if=lambda value: value == 0)
    stop_when_after: bool = Field(
        default=False, exclude_if=lambda value: value is False)
    after_any: list[str] = Field(
        default_factory=list, max_length=5,
        exclude_if=lambda value: not value)
    outcome: Literal["win", "loss"] | None = None

    @model_validator(mode="after")
    def _has_action(self):
        if not self.click and not self.key:
            raise ValueError("浏览器入口步骤必须指定 click 或 key 动作。")
        if self.after_any:
            if len(set(self.after_any)) != len(self.after_any):
                raise ValueError("浏览器入口步骤 after_any 不得包含重复状态。")
            if any(not isinstance(value, str) or not value.strip() or len(value) > 64
                   for value in self.after_any):
                raise ValueError("浏览器入口步骤 after_any 必须是非空状态字符串。")
            if self.after not in self.after_any:
                raise ValueError("浏览器入口步骤 after 必须包含在 after_any 中。")
        return self


class BrowserCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Name
    steps: list[BrowserStep] = Field(min_length=1, max_length=MAX_BROWSER_CASE_STEPS)


class GodotStep(BaseModel):
    """One approved interaction against the real Godot main scene.

    The game exposes ``se_state`` (or ``se_get_state()``) and
    ``se_drive(action)`` on its main-scene root node; see
    ``execution_plane.godot_release_entry`` for the producer contract.
    """

    model_config = ConfigDict(extra="forbid")

    id: Name
    action: Name
    before: str
    after: str
    outcome: Literal["win", "loss"] | None = None

    @model_validator(mode="after")
    def _changed(self):
        if self.before == self.after:
            raise ValueError("入口步骤必须断言输入前后的状态变化。")
        return self


class GodotCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Name
    steps: list[GodotStep] = Field(min_length=1, max_length=12)


class ReleaseContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: Name
    spec_version: Name
    approval_id: Name
    plan_sha256: Digest
    scenario_sha256: Digest
    scenario_files: dict[str, Digest]
    required_groups: list[Name] = Field(min_length=1)
    optional_groups: list[Name] = Field(default_factory=list)
    group_required_files: dict[Name, list[str]] = Field(default_factory=dict)
    engine: Name
    html_cases: list[BrowserCase] = Field(default_factory=list, max_length=8)
    browser_executable: str | None = None
    # exclude_if keeps pre-Godot contracts' identity hash unchanged when the
    # Godot fields are at their defaults, while still binding them into the
    # identity whenever a Godot contract actually declares cases/executable.
    godot_cases: list[GodotCase] = Field(
        default_factory=list, max_length=8, exclude_if=lambda value: not value)
    godot_executable: str | None = Field(
        default=None, exclude_if=lambda value: value is None)
    audit_backfill: dict[GitObject, Name] = Field(default_factory=dict)
    # 旧批次迁移：已派发组授权 graph 摘要指向被 supersedes 的旧计划；
    # 运营在契约里显式承认该链（exclude_if 保持旧契约 identity 不变）。
    superseded_plan_sha256s: list[Digest] = Field(
        default_factory=list, exclude_if=lambda value: not value)
    # 审计来源：None 表示显式运营审批配置；自动派生合同记录派生口径。
    # exclude_if 保持显式配置的 contract_sha256 / identity 逐字节不变。
    contract_source: str | None = Field(
        default=None, max_length=128,
        exclude_if=lambda value: value is None)

    @field_validator("engine", mode="before")
    @classmethod
    def _normalize_engine(cls, value):
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _consistent(self):
        groups = self.required_groups + self.optional_groups
        if len(groups) != len(set(groups)):
            raise ValueError("发布计划不能重复登记执行组。")
        if set(self.group_required_files) - set(groups):
            raise ValueError("组级必需文件必须归属已登记的执行组。")
        for paths in self.group_required_files.values():
            if any("\\" in path or any(part in {"", ".", ".."} for part in path.split("/"))
                   for path in paths):
                raise ValueError("组级必需文件必须使用 POSIX 相对路径。")
        if self.scenario_sha256 != stable_json_sha256(self.scenario_files):
            raise ValueError("审批场景摘要与文件清单不符。")
        for rel in self.scenario_files:
            if (not rel.startswith("game/tests/scenarios/") or "\\" in rel
                    or any(part in {"", ".", ".."} for part in rel.split("/"))):
                raise ValueError("场景文件必须是验收场景目录中的 POSIX 相对路径。")
        if self.engine in {"html5-web", "web-canvas-ts"} and not any(
                case.steps[-1].outcome for case in self.html_cases):
            raise ValueError("HTML 真实入口必须包含终局断言。")
        if self.engine == "godot4-2d":
            if self.html_cases:
                raise ValueError("Godot 发布契约不得混入 HTML 入口用例。")
            if not any(case.steps[-1].outcome for case in self.godot_cases):
                raise ValueError("Godot 真实入口必须包含终局断言。")
        elif self.godot_cases:
            raise ValueError("非 Godot 发布契约不得声明 Godot 入口用例。")
        return self

    @property
    def identity(self):
        return {
            "approval_id": self.approval_id, "plan_sha256": self.plan_sha256,
            "scenario_sha256": self.scenario_sha256,
            "contract_sha256": stable_json_sha256(self.model_dump(mode="json")),
        }

    def _match_binding(
        self, binding, *, allow_legacy_auto: bool = True
    ) -> tuple[bool, Optional[str]]:
        """Return (matched, legacy_auto_html_cases_profile_name).

        匹配顺序：
        1. 精确合同摘要（允许 approval_id 标签漂移，沿用既有安全口径）；
        2. 仅当本合同时 ``contract_source`` 明确是自动派生且引擎属 HTML 家族时，
           允许 ``html_cases`` 等于冻结的历史自动派生快照（v1 单步默认用例）；
           其余 plan/scenario/scenario_files/required_groups/engine/
           group_required_files/browser_executable/audit_backfill/superseded 链等
           全部实质字段仍由同一模型 dump 参与摘要校验，任一差异都不会命中。
        人工/运营显式合同（contract_source 非自动派生）永不进入第 2 步兼容。
        """
        if not isinstance(binding, dict):
            return False, None
        if set(binding) != {"approval_id", "plan_sha256",
                            "scenario_sha256", "contract_sha256"}:
            return False, None
        approval_id = binding.get("approval_id")
        if not isinstance(approval_id, str) or not 1 <= len(approval_id) <= 128:
            return False, None
        if (binding.get("plan_sha256") != self.plan_sha256
                or binding.get("scenario_sha256") != self.scenario_sha256):
            return False, None
        dump = self.model_dump(mode="json")
        dump["approval_id"] = approval_id
        target = binding.get("contract_sha256")
        if target == stable_json_sha256(dump):
            return True, None
        if not allow_legacy_auto:
            return False, None
        is_auto = str(self.contract_source or "").strip() == AUTO_RELEASE_CONTRACT_SOURCE
        if not is_auto or self.engine not in _HTML_ENTRY_ENGINES:
            return False, None
        # Canonical auto-derived approval id binds plan_sha256 prefix; a
        # hand-written operator contract that merely copies contract_source
        # without being produced by derive_auto_release_contract does not pass.
        expected_auto_approval = f"auto-g2-{self.plan_sha256[:12]}"[:128]
        if self.approval_id != expected_auto_approval:
            return False, None
        for profile_name, legacy_cases in _AUTO_HTML_CASES_LEGACY_PROFILES.items():
            legacy_dump = dict(dump)
            legacy_dump["html_cases"] = copy.deepcopy(legacy_cases)
            if target == stable_json_sha256(legacy_dump):
                return True, profile_name
        downgraded_cases, downgraded = _strip_auto_html_timing_terminal_fields(
            dump.get("html_cases")
        )
        if downgraded:
            legacy_dump = dict(dump)
            legacy_dump["html_cases"] = downgraded_cases
            if target == stable_json_sha256(legacy_dump):
                return True, _AUTO_HTML_CASES_PRE_TIMING_TERMINAL_PROFILE
        return False, None

    def binding_matches(self, binding) -> bool:
        """回执 release_binding 是否绑定本契约（允许仅 approval 标签漂移）。

        approval_id 是运营审批标签，不是契约实质：续跑脚本换批次标签
        重生成契约时标签会变，contract_sha256 随之变，但计划/场景/组/
        入口用例等实质字段不变，已合流回执不应因此失效（2026-12-22
        batch2：5 组绑定旧标签、联调组绑定新标签，发布门误拒 TECH）。
        放行条件可重算证明：把当前契约的 approval_id 换成回执标签后
        重算 contract_sha256 必须与回执一致——这证明旧契约与当前契约
        除标签外逐字段相同。任一实质字段不同（计划/场景/组/必需文件/
        引擎/入口用例/可执行文件/audit_backfill/superseded 链）重算
        必然不一致，仍拒绝，须走 audit_backfill 真复验重绑；伪造或
        篡改的 binding（字段缺失/多余、摘要对不上）同样拒绝。

        自动派生合同（contract_source=auto_derived_from_approved_plan）额外
        允许冻结的历史自动派生 html_cases 版本（如 Wave1 前的单步默认用例）；
        该兼容不改变实质字段校验，也不适用于人工/运营显式合同。
        """
        matched, _profile = self._match_binding(binding)
        return matched

    def binding_matches_current(self, binding) -> bool:
        """Current-contract binding match (exact or approval-label drift only).

        Unlike :meth:`binding_matches`, this never accepts a legacy auto-derived
        ``html_cases`` profile; deterministic rebind eligibility and explicit
        audit-backfill skip checks use this stricter predicate.
        """
        matched, _profile = self._match_binding(binding, allow_legacy_auto=False)
        return matched

    def auto_legacy_binding_profile(self, binding) -> Optional[str]:
        """If binding only drifted by a frozen legacy auto html_cases profile,
        return that profile name; otherwise ``None`` (exact or mismatch)."""
        matched, profile = self._match_binding(binding)
        return profile if matched else None

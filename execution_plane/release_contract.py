"""Operator-approved first-round release inputs, separate from L2's plan."""

from __future__ import annotations

from typing import Annotated, Literal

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
    stop_when_after: bool = Field(
        default=False, exclude_if=lambda value: value is False)
    outcome: Literal["win", "loss"] | None = None

    @model_validator(mode="after")
    def _has_action(self):
        if not self.click and not self.key:
            raise ValueError("浏览器入口步骤必须指定 click 或 key 动作。")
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
        """
        if not isinstance(binding, dict):
            return False
        if set(binding) != {"approval_id", "plan_sha256",
                            "scenario_sha256", "contract_sha256"}:
            return False
        approval_id = binding.get("approval_id")
        if not isinstance(approval_id, str) or not 1 <= len(approval_id) <= 128:
            return False
        if (binding.get("plan_sha256") != self.plan_sha256
                or binding.get("scenario_sha256") != self.scenario_sha256):
            return False
        dump = self.model_dump(mode="json")
        dump["approval_id"] = approval_id
        return binding.get("contract_sha256") == stable_json_sha256(dump)

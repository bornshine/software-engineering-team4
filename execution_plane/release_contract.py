"""Operator-approved first-round release inputs, separate from L2's plan."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from se_contracts.hashing import stable_json_sha256

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
GitObject = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Name = Annotated[str, Field(min_length=1, max_length=128)]
Selector = Annotated[str, Field(min_length=1, max_length=512)]


class BrowserStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Name
    click: Selector
    selector: Selector
    attribute: Selector | None = None
    before: str
    after: str
    outcome: Literal["win", "loss"] | None = None

    @model_validator(mode="after")
    def _changed(self):
        if self.before == self.after:
            raise ValueError("入口步骤必须断言输入前后的状态变化。")
        return self


class BrowserCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Name
    steps: list[BrowserStep] = Field(min_length=1, max_length=12)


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
    audit_backfill: dict[GitObject, Name] = Field(default_factory=dict)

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
        return self

    @property
    def identity(self):
        return {
            "approval_id": self.approval_id, "plan_sha256": self.plan_sha256,
            "scenario_sha256": self.scenario_sha256,
            "contract_sha256": stable_json_sha256(self.model_dump(mode="json")),
        }

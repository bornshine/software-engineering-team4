"""Deployment-owned execution policy (v1 + v2 BOOTSTRAP/multi-group support)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, TaskKind

Discipline = Literal["tech", "system", "narrative", "art", "audio"]
PROD_DISCIPLINES = ("system", "narrative", "art", "audio")
DISCIPLINES = {
    TaskKind.TECH: "tech",
    TaskKind.SYS: "system",
    TaskKind.NAR: "narrative",
    TaskKind.ART: "art",
    TaskKind.AUD: "audio",
}
GroupKind = Literal["production", "bootstrap", "integration"]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
PositiveInt = Annotated[int, Field(gt=0)]


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class CapacityPolicy(Policy):
    total: PositiveInt | None = None
    discipline: PositiveInt | None = None
    tech: PositiveInt | None = None
    system: PositiveInt | None = None
    narrative: PositiveInt | None = None
    art: PositiveInt | None = None
    audio: PositiveInt | None = None
    pending_review: PositiveInt | None = None


class BudgetPolicy(Policy):
    calls_cap: PositiveInt | None = None
    cost_cap: Annotated[float, Field(gt=0)] | None = None
    per_attempt_call_cap: PositiveInt | None = None


class ItemPolicy(Policy):
    task_id: Identifier
    rigidity: Literal["AUTO", "SAMPLE", "RIGID"] = "AUTO"
    landing: Literal["none", "required"] = "none"
    write_scope: list[str] | None = Field(default=None, min_length=1)
    depends_on: list[Identifier] = Field(default_factory=list)


class GroupPolicy(Policy):
    group_id: Identifier
    checkpoint: Identifier
    group_kind: GroupKind = "production"
    items: list[ItemPolicy] = Field(min_length=1)
    depends_on: list[Identifier] = Field(default_factory=list)
    business_milestones: list[str] | None = None
    sample_rates: dict[Discipline, Annotated[int, Field(ge=0, le=100)]] = Field(default_factory=dict)
    sample_seed: int = 0


class ExecutionTemplate(Policy):
    schema_version: Literal["execution-template/v1", "execution-template/v2"]
    project_id: Identifier
    spec_versions: list[Identifier] = Field(min_length=1)
    groups: list[GroupPolicy] = Field(min_length=1)
    max_items_per_group: Annotated[int, Field(gt=0, le=60)] = 60
    capacity: CapacityPolicy = Field(default_factory=CapacityPolicy)
    budget: BudgetPolicy = Field(default_factory=BudgetPolicy)
    example: bool = False

    @model_validator(mode="after")
    def unique_identifiers(self):
        unique(self.spec_versions, "spec_versions")
        unique([group.group_id for group in self.groups], "group_id")
        unique([group.checkpoint for group in self.groups], "checkpoint")
        unique([item.task_id for group in self.groups for item in group.items], "task_id")
        for group in self.groups:
            unique(group.depends_on, f"{group.group_id}.depends_on")
            unique(group.business_milestones or [], f"{group.group_id}.business_milestones")
            for item in group.items:
                unique(item.depends_on, f"{item.task_id}.depends_on")
                unique(item.write_scope or [], f"{item.task_id}.write_scope")
        return self

    def digest(self):
        return stable_json_sha256(
            self.model_dump(mode="json", exclude={"spec_versions", "example", "budget", "capacity"})
        )


def unique(values, field):
    if len(set(values)) != len(values):
        raise ValueError(f"{field} 包含重复项")


class _UniqueYaml(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        pairs = self.construct_pairs(node, deep=deep)
        unique([key for key, _ in pairs], "YAML 键")
        return dict(pairs)


def load_templates(paths, base_dir):
    if not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths):
        raise OrchestratorError("ERR_EXEC_CONFIG", "execution_templates 必须是 YAML 文件路径列表。")
    result = {}
    for name in paths:
        path = Path(name)
        if not path.is_absolute():
            path = base_dir / path
        try:
            template = ExecutionTemplate.model_validate(
                yaml.load(path.read_text(encoding="utf-8-sig"), Loader=_UniqueYaml)
            )
        except (OSError, yaml.YAMLError, ValueError, TypeError, ValidationError) as exc:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"执行模板 {path.name} 无效：{exc}") from exc
        for spec in template.spec_versions:
            key = template.project_id, spec
            if key in result:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{key[0]} {key[1]} 有多份执行模板。")
            result[key] = template
    return result

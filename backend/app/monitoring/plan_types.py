"""One business document for suggestions, manual edits, trials and immutable releases."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class PlanNode(StrictInput):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    parent_id: str = Field(default="", max_length=48)
    kind: Literal["formula", "dimension", "hypothesis", "investigation"]
    label: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=600)
    metric_key: str = Field(default="", max_length=128)
    operation: Literal["sum", "difference", "product", "ratio"] = "sum"
    operands: list[Key] = Field(default_factory=list, max_length=8)
    dimension: str = Field(default="", max_length=128)
    evidence_key: str = Field(default="", max_length=128)
    evidence_direction: Literal["any", "drop", "rise"] = "any"
    condition: Literal["always", "drop", "rise"] = "always"
    threshold: float = Field(default=0, ge=0)
    countercheck: str = Field(default="", max_length=400)
    source: str = Field(default="", max_length=400)


class PlanDocument(StrictInput):
    title: str = Field(min_length=1, max_length=100)
    objective: str = Field(default="", max_length=2000)
    nodes: list[PlanNode] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def valid_tree(self):
        parents = {n.id: n.parent_id for n in self.nodes}
        if len(parents) != len(self.nodes):
            raise ValueError("同一方案内的分析步骤不能重复。")
        for key in parents:
            path = set()
            while key:
                if key not in parents:
                    raise ValueError("上级步骤已不存在，请重新选择。")
                if key in path:
                    raise ValueError("分析步骤不能相互引用为上级。")
                path.add(key)
                if len(path) > 5:
                    raise ValueError("最多支持五层分析步骤。")
                key = parents[key]
        return self

    def references(self, root: str) -> set[str]:
        keys = {root}
        for node in self.nodes:
            keys.update(k for k in [node.metric_key, node.evidence_key, *node.operands] if k)
        return keys


class Revision(StrictInput):
    expected_revision: int = Field(strict=True, ge=1)


class CreatePlan(StrictInput):
    metric_key: Key
    definition_ref: Key | None = None
    draft: PlanDocument


class EditPlan(Revision):
    definition_ref: Key | None = None
    draft: PlanDocument


class PeriodPair(StrictInput):
    base_period: str = Field(pattern=r"^\d{4}-\d{2}(-\d{2})?$")
    target_period: str = Field(pattern=r"^\d{4}-\d{2}(-\d{2})?$")


class Trial(Revision):
    version: int | None = Field(default=None, strict=True, ge=1)
    pairs: list[PeriodPair] = Field(min_length=1, max_length=5)
    scope: dict[Key, Annotated[str, StringConstraints(min_length=1, max_length=512)] | int | float] = Field(
        default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def distinct_pairs(self):
        if len({(p.base_period, p.target_period) for p in self.pairs}) != len(self.pairs):
            raise ValueError("请移除重复的对比期间。")
        return self


class Publish(Revision):
    reason: str = Field(min_length=1, max_length=300)


class Rollback(Publish):
    version: int = Field(strict=True, ge=1)


class Binding(Revision):
    watch_id: Key
    watch_version: int = Field(strict=True, ge=1)
    version: int | None = Field(strict=True, ge=1)

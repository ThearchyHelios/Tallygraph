"""Bounded, typed, declarative input to the semantic compiler. No source SQL."""
from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator

from ..contracts import Contract, Label, Member, digest
from .binding import Column, DateKind
from . import predicates


class Test(Contract):
    field: Column
    op: Literal["eq", "ne", "gt", "ge", "lt", "le", "in", "not_in", "is_null", "present"]
    values: list[Annotated[str, StringConstraints(strip_whitespace=False)] | StrictInt | StrictBool] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def arity(self) -> Self:
        if self.op in {"is_null", "present"}:
            valid = not self.values
        elif self.op in {"in", "not_in"}:
            valid = bool(self.values)
        else:
            valid = len(self.values) == 1
        if not valid:
            raise ValueError("请核对条件取值个数。")
        return self


# Disjunction of nonempty conjunctions. An absent restriction is the empty outer list.
Expression = list[list[Test]]


def fields(expr: Expression) -> set[str]:
    if len(expr) > 32 or any(not group or len(group) > 32 for group in expr):
        raise ValueError("条件分支为空或超过可校验范围。")
    return {test.field for group in expr for test in group}


class Input(Contract):
    op: Literal["sum", "count"]
    field: Column | None = None
    where: Expression = Field(default_factory=list)

    @model_validator(mode="after")
    def typed(self) -> Self:
        if bool(self.field) != (self.op == "sum"):
            raise ValueError("求和必须指定一个数值字段，计数按事实身份，不指定字段。")
        fields(self.where)
        return self


class Interpretation(Contract):
    meaning: Label
    quote: Label
    population: Expression = Field(default_factory=list)
    left: Input
    right: Input | None = None

    def inputs(self):
        return {k: v for k, v in (("left", self.left), ("right", self.right)) if v is not None}

    def columns(self) -> set[str]:
        used = fields(self.population)
        for term in (self.left, self.right):
            if term:
                used.update(fields(term.where))
                if term.field:
                    used.add(term.field)
        return used


class Relation(Contract):
    table: Member
    keys: list[Column] = Field(min_length=1, max_length=8)
    day: Column
    date_kind: DateKind = Field(default="business_date", exclude_if=lambda v: v == "business_date")


class Proposal(Contract):
    name: Label
    unit: str = Field(max_length=40)
    fact: Relation
    roster: Relation | None = None
    axes: dict[Column, Label]
    types: dict[Column, predicates.Kind] = Field(default_factory=dict)
    variants: list[Interpretation] = Field(min_length=1, max_length=5)
    question: str = Field(default="", max_length=700)
    unresolved: list[Label] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def typed(self) -> Self:
        if len(set(self.axes.values())) != len(self.axes) or len(self.axes) > 24:
            raise ValueError("业务角色请使用可区分的名称，最多 24 个。")
        if self.roster and (self.roster.table == self.fact.table or
                              len(self.roster.keys) != len(self.fact.keys)):
            raise ValueError("应报依据须独立于明细，业务键须逐一对应。")
        for relation in (self.fact, self.roster):
            if relation and relation.day in relation.keys:
                raise ValueError("业务日期会自动加入身份，keys 只写日期之外的唯一键。")
            if relation and len(set(relation.keys)) != len(relation.keys):
                raise ValueError("业务键不能重复。")
        seen = set()
        for v in self.variants:
            v.columns()
            key = digest(v.model_dump(exclude={"quote", "meaning"}))
            if key in seen:
                raise ValueError("候选计算内容相同。明确区分条件或保留一项。")
            seen.add(key)
        if len(seen) > 1 and not self.question:
            raise ValueError("有不同计算解释，须询问能区分其后果的问题。")
        return self

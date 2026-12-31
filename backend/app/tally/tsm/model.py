"""TSM 1.0 portable definitions. No database IDs, SQL, or customer approvals here."""
from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from ..contracts import Contract, Key, Label, Member, Operation, number


class Dimension(Contract):
    label: Label
    entity: Key
    role: Key
    path: list[Key] = Field(default_factory=list, max_length=8)
    membership: Literal["exclusive", "overlapping"] = "exclusive"
    required_filter: bool = False
    allow_unknown: bool = False


class Fact(Contract):
    label: Label
    grain: Label
    clock: Key = "business_date"
    revision: Literal["rows", "unique", "latest", "increments", "effective_view"] = "rows"
    coverage: Literal["each_day", "window", "sparse"] = "each_day"
    missing_group: Literal["unknown", "structural_zero"] = "unknown"
    # Ordered filters on the effective logical members. Never applied to raw revisions.
    population: dict[Key, list[Member]] = Field(default_factory=dict)


class Measure(Contract):
    label: Label
    fact: Key
    unit: str = Field(default="", max_length=40)
    state: Literal["sum", "count", "distinct", "min", "max", "latest"] = "sum"
    missing: Literal["reject", "zero", "skip"] = "reject"
    domain: Literal["signed", "nonnegative", "positive"] = "signed"


class Formula(Contract):
    label: Label
    op: Literal["add", "subtract", "multiply", "divide", "constant"]
    inputs: list[Key] = Field(default_factory=list, max_length=12)
    value: str | None = None
    unit: str = Field(default="", max_length=40)
    denominator: Literal["positive", "nonzero"] = "positive"

    @model_validator(mode="after")
    def arity(self) -> Self:
        if self.op == "constant":
            if self.inputs or self.value is None:
                raise ValueError("常数节点只接受一个数值。")
            number(self.value)
        elif self.value is not None or len(self.inputs) < 2 or (
            self.op in ("divide", "subtract") and len(self.inputs) != 2
        ):
            raise ValueError("核对公式的位置参数个数和顺序。")
        return self


class Hypothesis(Contract):
    label: Label
    subject: Key
    proposition: Label
    alternative: Label
    category: Literal["data", "definition", "operations", "environment"] = "operations"
    signal: Literal["manual", "share", "within", "net"] = "manual"
    mode: Literal["occurrence", "interval"] = "interval"
    direction: Literal["increase", "decrease", "either"] = "either"
    before_minutes: int = Field(default=0, ge=0, le=525600)
    after_minutes: int = Field(default=0, ge=0, le=525600)
    support: list[Member] = Field(min_length=1, max_length=40)
    require_all_support: bool = False
    contradict: list[Member] = Field(min_length=1, max_length=40)
    evidence_limit: Label

    @model_validator(mode="after")
    def disjoint(self) -> Self:
        if set(self.support) & set(self.contradict):
            raise ValueError("同一个事实状态不能同时作为支持和反证规则。")
        if len(set(self.support)) != len(self.support) or len(set(self.contradict)) != len(self.contradict):
            raise ValueError("支持与反证状态不得重复。")
        return self


class Policy(Contract):
    entry: Literal["midpoint", "entry_net"] = "midpoint"
    compare: Literal["difference", "percentage_points", "relative"] = "difference"
    unequal_months: Literal["reject", "calendar_month", "daily_rate"] = Field(
        default="reject", exclude_if=lambda v: v == "reject")
    direction: Literal["higher", "lower", "neutral"] = "neutral"
    # An additional additive or ratio representation must be an identity in the formula domain.
    ratio: tuple[Key, Key] | None = None
    min_group_size: int = Field(default=1, ge=1, le=100000)
    allow_binary_float: bool = False
    max_groups: int = Field(default=5000, ge=1, le=20000)
    allowed: list[Operation] = Field(default_factory=lambda: [f"C{i:02d}" for i in range(1, 11)])


class ModelRevision(Contract):
    object_id: Key
    name: Label
    aliases: list[Label] = Field(default_factory=list, max_length=50)
    description: str = Field(default="", max_length=4000)
    owner: Label
    basis: Label
    population: Label
    unit: str = Field(default="", max_length=40)
    # Percentage metrics are stored as rates (0..1 is displayed as 0..100 %).
    format: Literal["number", "percent"] = "number"
    digits: int = Field(default=2, ge=0, le=8)
    dimensions: dict[Key, Dimension] = Field(default_factory=dict, max_length=64)
    facts: dict[Key, Fact] = Field(default_factory=dict, max_length=24)
    measures: dict[Key, Measure] = Field(default_factory=dict, max_length=48)
    formulas: dict[Key, Formula] = Field(default_factory=dict, max_length=64)
    output: Key
    policy: Policy = Field(default_factory=Policy)
    hypotheses: dict[Key, Hypothesis] = Field(default_factory=dict, max_length=30)

    @property
    def scalar(self) -> bool:
        return not self.measures

    @property
    def ratio(self) -> tuple[str, str] | None:
        if self.policy.ratio:
            return self.policy.ratio
        top = self.formulas.get(self.output)
        if top and top.op == "divide" and all(self.additive(k) for k in top.inputs):
            return top.inputs[0], top.inputs[1]
        return None

    def additive(self, key: str) -> bool:
        if key not in self.measures and key not in self.formulas:
            return False
        return all(self.measures[k].state in ("sum", "count") if k in self.measures
                   else self.formulas[k].op in ("add", "subtract") for k in self.order(key))

    def order(self, root: str | None = None) -> list[str]:
        ordered: list[str] = []
        active: set[str] = set()

        def visit(key: str) -> None:
            if key in active or len(active) > 24:
                raise ValueError(f"公式 {key} 存在循环或超过 24 层。")
            if key in ordered:
                return
            if key in self.formulas:
                active.add(key)
                for child in self.formulas[key].inputs:
                    visit(child)
                active.remove(key)
            elif key not in self.measures:
                raise ValueError(f"找不到公式输入 {key}。")
            ordered.append(key)
        visit(root or self.output)
        return ordered

    @model_validator(mode="after")
    def closed(self) -> Self:
        if "C01" not in self.policy.allowed:
            raise ValueError("可执行发布至少应允许读取原值。")
        if self.policy.compare == "percentage_points" and self.format != "percent":
            raise ValueError("百分点比较要求按比率存储的百分数口径。")
        for h in self.hypotheses.values():
            if h.subject not in self.dimensions:
                raise ValueError(f"找不到调查主体 {h.subject} 对应的维度。")
        if self.scalar:
            if self.facts or self.formulas or self.policy.ratio:
                raise ValueError("纯标量输出不能声明未实现的事实或公式。")
            return self
        if set(self.formulas) & set(self.measures):
            raise ValueError("基础量与公式节点标识重复。")
        if set(self.order()) != set(self.measures) | set(self.formulas):
            raise ValueError("存在游离的基础量或公式。每个输入须能追溯到公开输出。")
        if set(self.facts) != {m.fact for m in self.measures.values()}:
            raise ValueError("请核对每个基础量的事实引用。")
        for fact in self.facts.values():
            if not set(fact.population) <= self.dimensions.keys() or not all(fact.population.values()):
                raise ValueError("事实范围只能引用已定义维度上的非空成员集合。")
        units = {k: v.unit for k, v in self.measures.items()}
        for key in self.order():
            if key in self.measures:
                continue
            node = self.formulas[key]
            units[key] = node.unit
            if node.op in ("add", "subtract"):
                inputs = {units[k] for k in node.inputs}
                if len(inputs) > 1 or node.unit and inputs != {node.unit}:
                    raise ValueError(f"公式 {key} 不能直接加减不同单位的量。")
                units[key] = inputs.pop()
        if self.policy.ratio:
            if not all(self.additive(k) for k in self.policy.ratio):
                raise ValueError("比率分解的分子、分母须为可加基础量。")
            # Prove a multiplicative identity, keeping every divide guard in the ordered graph.
            powers: dict[str, dict[str, int]] = {}
            components = {node for key in self.policy.ratio for node in self.order(key)}
            for key in self.order():
                if key in self.measures or key in components:
                    powers[key] = {key: 1}
                    continue
                op = self.formulas[key]
                if op.op not in ("multiply", "divide"):
                    raise ValueError("不能证明该公式等价于指定比率。")
                row: dict[str, int] = {}
                for i, child in enumerate(op.inputs):
                    sign = -1 if i and op.op == "divide" else 1
                    for k, p in powers[child].items():
                        row[k] = row.get(k, 0) + sign * p
                powers[key] = {k: v for k, v in row.items() if v}
            n, d = self.policy.ratio
            if n == d or powers[self.output] != {n: 1, d: -1}:
                raise ValueError("指定比率与原始公式不等价。")
        return self

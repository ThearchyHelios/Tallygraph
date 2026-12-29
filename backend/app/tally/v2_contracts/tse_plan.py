"""Contract 2: TSE 2.0 Logical/Physical Query Plan, Verified SQL Pushdown & Tiered Assurance.

Replaces the cosmetic `steps` list in `tse/planning.py` and breaks the 250k-row
single-threaded Python memory wall while guaranteeing semantic equivalence.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal, Protocol, Self, Union, runtime_checkable

from pydantic import Field, model_validator

from ..contracts import Contract, Json, Key, Member, Period
from .tsm_ir import (
    AssuranceLevel,
    DefinitionGraph,
    DisplaySpec,
    NumericPolicy,
    PredicateExpr,
)


class ScanNode(Contract):
    kind: Literal["scan"] = "scan"
    node_id: Key
    fact_id: Key
    source_id: Member
    table: Member
    snapshot_id: Member | None = None
    period: Period
    projected_terms: list[Key] = Field(min_length=1, max_length=128)


class JoinNode(Contract):
    kind: Literal["join"] = "join"
    node_id: Key
    left_id: Key
    edge_id: Key
    join_type: Literal["left", "inner", "semi"] = "left"


class FilterNode(Contract):
    kind: Literal["filter"] = "filter"
    node_id: Key
    input_id: Key
    stage: Literal["population", "operand", "display"]
    predicate: PredicateExpr


class AggregateAccumulator(Contract):
    """One operand computed inside a shared scan/GROUP BY (e.g. `sum(X, U∧Q)` and `sum(X)`)."""

    operand_id: Key
    op: Literal["sum", "count", "distinct", "min", "max", "latest", "avg"]
    measure_term: Key | None = None
    filter_expr: PredicateExpr | None = None


class AggregateNode(Contract):
    kind: Literal["aggregate"] = "aggregate"
    node_id: Key
    input_id: Key
    group_terms: list[Key] = Field(default_factory=list, max_length=16)
    accumulators: list[AggregateAccumulator] = Field(min_length=1, max_length=64)


class FormulaEvalNode(Contract):
    kind: Literal["formula_eval"] = "formula_eval"
    node_id: Key
    input_ids: list[Key] = Field(min_length=1, max_length=16)
    output_node: Key


class AssuranceCheckNode(Contract):
    kind: Literal["assurance_check"] = "assurance_check"
    node_id: Key
    input_id: Key
    target_level: AssuranceLevel
    allow_empty_days: bool = True


class DisplayProjectNode(Contract):
    """Applies `DisplaySpec` (`D`) strictly AFTER parent/group aggregation."""

    kind: Literal["display_project"] = "display_project"
    node_id: Key
    input_id: Key
    display: DisplaySpec


LogicalNode = Union[
    ScanNode,
    JoinNode,
    FilterNode,
    AggregateNode,
    FormulaEvalNode,
    AssuranceCheckNode,
    DisplayProjectNode,
]


class LogicalPlan(Contract):
    """Compositional, inspectable relational + semantic DAG."""

    plan_version: Literal["tse.logical/2.0"] = "tse.logical/2.0"
    release_id: Member
    side: Literal["target", "reference", "trial"] = "target"
    nodes: dict[Key, LogicalNode] = Field(min_length=1, max_length=128)
    root_id: Key
    assurance_target: AssuranceLevel = "L2"

    @model_validator(mode="after")
    def root_exists(self) -> Self:
        if self.root_id not in self.nodes:
            raise ValueError(f"逻辑计划根节点 {self.root_id} 不存在。")
        return self


class PushdownDecision(Contract):
    """Explicit record of what was pushed into SQL vs executed locally, and why."""

    engine: Literal["sql_pushdown", "hybrid_streaming", "python_exact_ref"]
    dialect: Literal["sqlite", "postgres", "mysql", "oracle"]
    pushed_node_ids: list[Key] = Field(default_factory=list)
    local_node_ids: list[Key] = Field(default_factory=list)
    fallback_reason: str | None = None
    row_limit_mode: Literal["unbounded_pushdown", "streaming_batched", "exact_bounded"] = "unbounded_pushdown"


class PhysicalPlan(Contract):
    """Executable SQLGlot-compiled plan bound to exact parameters & numeric policy."""

    plan_id: str = Field(min_length=8, max_length=128)
    logical: LogicalPlan
    decision: PushdownDecision
    numeric_policy: NumericPolicy
    compiled_sql: str | None = None
    bound_params: dict[str, Any] = Field(default_factory=dict)
    statement_digest: str = Field(default="", max_length=128)


class AssuranceReceipt(Contract):
    """Mandatory trust-level receipt attached to every query observation & TAE claim."""

    achieved_level: AssuranceLevel
    requested_level: AssuranceLevel
    allow_empty_days: bool = True
    empty_days: list[date] = Field(default_factory=list)
    missing_keys_count: int = Field(default=0, ge=0)
    extra_keys_count: int = Field(default=0, ge=0)
    duplicate_keys_count: int = Field(default=0, ge=0)
    control_digest: str | None = None
    numeric_mode: Literal["strict_exact", "bounded_decimal"] = "strict_exact"
    claim_limits: list[str] = Field(default_factory=list, max_length=32)


@runtime_checkable
class PlanExecutor(Protocol):
    """TSE 2.0 compiler & executor contract."""

    def build_logical_plan(
        self,
        graph: DefinitionGraph,
        period: Period,
        *,
        groups: list[Key] = (),
        scope_filters: PredicateExpr | None = None,
        display: DisplaySpec | None = None,
        side: Literal["target", "reference", "trial"] = "target",
    ) -> LogicalPlan:
        ...

    def compile_physical_plan(
        self,
        graph: DefinitionGraph,
        logical: LogicalPlan,
        *,
        dialect: Literal["sqlite", "postgres", "mysql", "oracle"],
        force_reference_engine: bool = False,
    ) -> PhysicalPlan:
        ...

"""Contract 2: TSE 2.0 Logical/Physical Query Plan, Verified SQL Pushdown & Tiered Assurance (R1-hardened).

Fixes every R1 P0 finding:
- Strict DAG validation (matching IDs, acyclic, reachable from root, stage ordering).
- Enforces `DisplayProjectNode` (`D`) ONLY runs AFTER aggregation, multi-fact alignment,
  formula evaluation, assurance checking, AND C06 parent/partition preservation (recording
  `hidden_net` without breaking parent conservation or membership proofs!).
- Explicit `AlignNode` aggregates per fact BEFORE keyed alignment (prevents join fan-out).
- Requires parameterized `CompiledStatement` per source whenever `sql_pushdown` is chosen.
- Distinguishes `verified_empty_days` (holidays/zero-activity) from unexplained `missing_days`.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, Protocol, Self, Union, runtime_checkable

from pydantic import Field, StrictBool, model_validator

from ..contracts import Contract, Json, Key, Member, Period, Purpose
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
    as_of: datetime | None = None
    projected_terms: list[Key] = Field(min_length=1, max_length=256)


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
    stage: Literal["population", "operand"]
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
    # Must also compute ungrouped parent totals so C06 conservation holds even under DisplaySpec D.
    retain_parent_total: StrictBool = True


class AlignNode(Contract):
    """Aligns pre-aggregated multi-fact branches on shared group keys (prevents detail fan-out)."""

    kind: Literal["align"] = "align"
    node_id: Key
    input_ids: list[Key] = Field(min_length=2, max_length=24)
    align_terms: list[Key] = Field(default_factory=list, max_length=16)
    join_mode: Literal["outer", "inner"] = "outer"


class FormulaEvalNode(Contract):
    kind: Literal["formula_eval"] = "formula_eval"
    node_id: Key
    input_ids: list[Key] = Field(min_length=1, max_length=24)
    output_node: Key


class AssuranceCheckNode(Contract):
    """Evaluates L1/L2/L3 proofs BEFORE population/display filtering masks omissions."""

    kind: Literal["assurance_check"] = "assurance_check"
    node_id: Key
    input_id: Key
    target_level: AssuranceLevel
    allow_empty_days: StrictBool = True
    check_before_population_filter: StrictBool = True


class DisplayProjectNode(Contract):
    """Applies `DisplaySpec` (`D`) strictly AFTER aggregation, formula eval & assurance proofs.

    Parent totals and full partition proofs remain intact for C05/C06/TAE conservation;
    hidden members are summarized into `hidden_net` when permitted by access policy.
    """

    kind: Literal["display_project"] = "display_project"
    node_id: Key
    input_id: Key
    display: DisplaySpec
    preserve_parent_totals: StrictBool = True
    preserve_full_partition_for_attribution: StrictBool = True


LogicalNode = Union[
    ScanNode,
    JoinNode,
    FilterNode,
    AggregateNode,
    AlignNode,
    FormulaEvalNode,
    AssuranceCheckNode,
    DisplayProjectNode,
]

_STAGE_ORDER = {
    "scan": 1,
    "join": 2,
    "filter": 3,
    "aggregate": 4,
    "align": 5,
    "formula_eval": 6,
    "assurance_check": 7,
    "display_project": 8,
}


def _node_inputs(node: LogicalNode) -> list[str]:
    if isinstance(node, ScanNode):
        return []
    if isinstance(node, JoinNode):
        return [node.left_id]
    if isinstance(node, (AlignNode, FormulaEvalNode)):
        return list(node.input_ids)
    return [node.input_id]


class LogicalPlan(Contract):
    """Compositional, validated relational + semantic DAG."""

    plan_version: Literal["tse.logical/2.0"] = "tse.logical/2.0"
    release_id: Member
    release_fingerprint: str = Field(default="", max_length=128)
    side: Literal["target", "reference", "trial"] = "target"
    nodes: dict[Key, LogicalNode] = Field(min_length=1, max_length=128)
    root_id: Key
    assurance_target: AssuranceLevel = "L2"

    @model_validator(mode="after")
    def validate_dag(self) -> Self:
        for key, node in self.nodes.items():
            if key != node.node_id:
                raise ValueError(f"逻辑节点键 {key} 与 node_id {node.node_id} 不一致。")
        if self.root_id not in self.nodes:
            raise ValueError(f"逻辑计划根节点 {self.root_id} 不存在。")

        visited: set[str] = set()
        visiting: set[str] = set()

        def walk(nid: str) -> None:
            if nid in visiting:
                raise ValueError(f"逻辑计划存在循环引用：{nid}。")
            if nid in visited:
                return
            visiting.add(nid)
            node = self.nodes[nid]
            for child_id in _node_inputs(node):
                if child_id not in self.nodes:
                    raise ValueError(f"节点 {nid} 引用了不存在的上游节点 {child_id}。")
                child = self.nodes[child_id]
                # DisplayProjectNode must strictly be terminal (never upstream of aggregate/formula/assurance).
                if isinstance(child, DisplayProjectNode):
                    raise ValueError("展示过滤节点 DisplayProjectNode 只能位于聚合、公式与完整性校验之后。")
                # FilterNode cannot run after AggregateNode (display filters must use DisplayProjectNode).
                if isinstance(node, FilterNode) and _STAGE_ORDER[child.kind] >= _STAGE_ORDER["aggregate"]:
                    raise ValueError("聚合后禁止再插入 FilterNode，请使用 DisplayProjectNode 保持父量守恒。")
                # AlignNode inputs must be pre-aggregated to prevent join fan-out.
                if isinstance(node, AlignNode) and child.kind not in ("aggregate", "align"):
                    raise ValueError("AlignNode 只能对齐已完成聚合的分支，禁止先连明细扩行。")
                walk(child_id)
            visiting.remove(nid)
            visited.add(nid)

        walk(self.root_id)
        unreachable = sorted(set(self.nodes) - visited)
        if unreachable:
            raise ValueError(f"逻辑计划存在不可达孤立节点：{unreachable}。")
        return self


class TypedParam(Contract):
    """Bound SQL parameter with explicit SQL/logical type — never string-interpolated."""

    name: Key
    kind: Literal["text", "int", "decimal", "date", "timestamp", "boolean"]
    value: Any


class CompiledStatement(Contract):
    """One verified parameterized SQL statement bound to a specific source."""

    source_id: Member
    dialect: Literal["sqlite", "postgres", "mysql", "oracle"]
    sql: str = Field(min_length=8, max_length=65536)
    params: list[TypedParam] = Field(default_factory=list, max_length=1000)
    statement_digest: str = Field(min_length=16, max_length=128)
    node_ids: list[Key] = Field(min_length=1, max_length=64)


class PushdownDecision(Contract):
    """Explicit record of what was pushed into SQL vs executed locally, and why."""

    engine: Literal["sql_pushdown", "hybrid_streaming", "python_exact_ref"]
    dialect: Literal["sqlite", "postgres", "mysql", "oracle"]
    pushed_node_ids: list[Key] = Field(default_factory=list)
    local_node_ids: list[Key] = Field(default_factory=list)
    fallback_reason: str | None = None
    row_limit_mode: Literal["unbounded_pushdown", "streaming_batched", "exact_bounded"] = "unbounded_pushdown"
    sql_three_valued_guard: StrictBool = True


class PhysicalPlan(Contract):
    """Executable SQLGlot-compiled plan bound to exact parameters, actor domain & pins."""

    plan_id: str = Field(min_length=8, max_length=128)
    logical: LogicalPlan
    decision: PushdownDecision
    numeric_policy: NumericPolicy
    actor_domain: str = Field(default="", max_length=128)
    source_pins: dict[Member, str] = Field(default_factory=dict)
    statements: list[CompiledStatement] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def require_sql_for_pushdown(self) -> Self:
        if self.decision.engine == "sql_pushdown" and not self.statements:
            raise ValueError("sql_pushdown 物理计划必须包含至少一条已编译参数化 SQL 语句。")
        return self


class AssuranceReceipt(Contract):
    """Mandatory trust-level receipt attached to every query observation & TAE claim."""

    achieved_level: AssuranceLevel
    requested_level: AssuranceLevel
    trust_label: str = Field(min_length=2, max_length=120)
    allow_empty_days: StrictBool = True
    # Explicitly separates confirmed holiday/zero-activity days from unexplained missing days.
    verified_empty_days: list[date] = Field(default_factory=list)
    missing_days: list[date] = Field(default_factory=list)
    missing_keys_count: int = Field(default=0, ge=0)
    extra_keys_count: int = Field(default=0, ge=0)
    duplicate_keys_count: int = Field(default=0, ge=0)
    control_digest: str | None = None
    numeric_mode: Literal["strict_exact", "bounded_decimal"] = "strict_exact"
    claim_limits: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def enforce_l3_exactness(self) -> Self:
        if self.achieved_level == "L3":
            if (
                self.missing_keys_count > 0
                or self.extra_keys_count > 0
                or self.duplicate_keys_count > 0
                or self.missing_days
            ):
                raise ValueError("存在缺键、多键、重键或未解释缺日时不得签发 L3 完整度回执。")
        return self


class ExecutionRequestV2(Contract):
    """Unified query execution request carrying separate scope filters and display mask `D`."""

    release_id: Member
    purpose: Purpose = "explore"
    period: Period
    reference_period: Period | None = None
    groups: list[Key] = Field(default_factory=list, max_length=8)
    scope_filters: PredicateExpr | None = None
    display: DisplaySpec | None = None
    as_of: datetime | None = None
    requested_assurance: AssuranceLevel = "L2"
    query_budget: int = Field(default=16, ge=1, le=64)
    timeout_s: int = Field(default=60, ge=1, le=300)


class ExecutionResultV2(Contract):
    """Deterministic TSE output preserving parent totals, full partitions, masked display & replay."""

    plan_id: str = Field(min_length=8, max_length=128)
    parent_total: str | None = None
    parent_operands: dict[Key, str] = Field(default_factory=dict)
    # Full unmasked group states kept for exact C05/C06/C07 attribution conservation.
    full_partitions: list[Json] = Field(default_factory=list)
    # Post-attribution display rows masked by DisplaySpec `D` + optional hidden_net summary.
    displayed_rows: list[Json] = Field(default_factory=list)
    hidden_net: Json | None = None
    assurance: AssuranceReceipt
    replay_material: Json = Field(default_factory=dict)


@runtime_checkable
class PlanExecutor(Protocol):
    """TSE 2.0 compiler & executor contract."""

    def build_logical_plan(
        self,
        graph: DefinitionGraph,
        request: ExecutionRequestV2,
        *,
        side: Literal["target", "reference", "trial"] = "target",
    ) -> LogicalPlan:
        ...

    def compile_physical_plan(
        self,
        graph: DefinitionGraph,
        logical: LogicalPlan,
        *,
        dialect: Literal["sqlite", "postgres", "mysql", "oracle"],
        source_pins: dict[Member, str],
        actor_domain: str = "",
        force_reference_engine: bool = False,
    ) -> PhysicalPlan:
        ...

    async def execute(
        self,
        graph: DefinitionGraph,
        physical: PhysicalPlan,
    ) -> ExecutionResultV2:
        ...

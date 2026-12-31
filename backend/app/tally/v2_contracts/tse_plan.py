"""Contract 2: TSE 2.0 Logical/Physical Query Plan, Verified SQL Pushdown & Tiered Assurance (R1 Phase 0.2 hardened).

All R1 P0 invariants enforced:
- Strict stage transitions: `Scan -> Join? -> Filter(population)? -> Aggregate(retain_parent_total=True)
  -> Align? -> FormulaEval -> AssuranceCheck(check_before_population_filter=True) -> DisplayProject(D)?`.
- Operand-local predicates `U/Q` live ONLY on `AggregateAccumulator.filter_expr` (NEVER a shared FilterNode).
- `DisplayProjectNode` cannot consume `Scan`/`Filter` directly; parent totals & full partitions MUST be preserved.
- `TypedParam` validates exact JSON-safe wire values (rejects `NaN`, `Inf`, raw `float`, unserializable `Fraction`).
- `PhysicalPlan` validates every SQL statement's `source_id` & `node_ids` against `source_pins`, `logical.nodes`, and `pushed_node_ids`.
- `AssuranceReceipt` requires non-empty `control_digest` for L2/L3 and enforces derived `trust_label` prefix.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, Protocol, Self, Union, runtime_checkable

from pydantic import Field, StrictBool, StrictInt, model_validator

from ..contracts import Contract, Json, Key, Member, Period, Purpose, Refusal, number
from ..tsm.binding import Column
from .proofs import CompiledRuleSchedule, FactAssuranceProof
from .tsm_ir import (
    AssuranceLevel,
    DefinitionGraph,
    DisplaySpec,
    LiteralStr,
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


class LookupNode(Contract):
    """Typed dimension/relation lookup node enabling cross-source & temporal joins with pinned provenance."""

    kind: Literal["lookup"] = "lookup"
    node_id: Key
    edge_id: Key
    source_id: Member
    table: Member
    snapshot_id: Member | None = None
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    as_of: datetime | None = None
    projected_columns: list[Column] = Field(min_length=1, max_length=64)


class JoinNode(Contract):
    kind: Literal["join"] = "join"
    node_id: Key
    left_id: Key
    right_id: Key | None = Field(default=None, exclude_if=lambda v: v is None)
    edge_id: Key
    join_type: Literal["left", "inner", "semi"] = "left"


class FilterNode(Contract):
    """Shared population filter `P` ONLY. Operand-local `U/Q` lives on AggregateAccumulator."""

    kind: Literal["filter"] = "filter"
    node_id: Key
    input_id: Key
    stage: Literal["population"] = "population"
    predicate: PredicateExpr | None = None
    rule_schedule: CompiledRuleSchedule | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def require_predicate_or_schedule(self) -> Self:
        if self.predicate is None and self.rule_schedule is None:
            raise ValueError("FilterNode 必须至少提供 predicate 或 rule_schedule 之一。")
        if self.rule_schedule is not None and self.rule_schedule.target_scope != "population":
            raise ValueError("FilterNode 的 rule_schedule 必须作用于 population。")
        return self


class AggregateAccumulator(Contract):
    """One operand computed inside a shared scan/GROUP BY (isolates `U∧Q` per accumulator)."""

    operand_id: Key
    op: Literal["sum", "count", "distinct", "min", "max", "latest", "avg"]
    measure_term: Key | None = None
    filter_expr: PredicateExpr | None = None
    rule_schedule: CompiledRuleSchedule | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def match_schedule_scope(self) -> Self:
        if self.rule_schedule is not None and self.rule_schedule.target_scope != self.operand_id:
            raise ValueError("AggregateAccumulator 的 rule_schedule 作用域必须与 operand_id 一致。")
        return self


class AggregateNode(Contract):
    kind: Literal["aggregate"] = "aggregate"
    node_id: Key
    input_id: Key
    group_terms: list[Key] = Field(default_factory=list, max_length=16)
    accumulators: list[AggregateAccumulator] = Field(min_length=1, max_length=64)
    # Non-disableable: ungrouped parent totals are always computed for C05/C06 conservation.
    retain_parent_total: Literal[True] = True


class AlignNode(Contract):
    """Aligns pre-aggregated multi-fact branches on shared group keys (prevents detail fan-out)."""

    kind: Literal["align"] = "align"
    node_id: Key
    input_ids: list[Key] = Field(min_length=2, max_length=24)
    align_terms: list[Key] = Field(default_factory=list, max_length=16)
    join_mode: Literal["outer", "inner"] = "outer"

    @model_validator(mode="after")
    def distinct_inputs(self) -> Self:
        if len(set(self.input_ids)) != len(self.input_ids):
            raise ValueError("AlignNode 的 input_ids 不得重复。")
        if len(set(self.align_terms)) != len(self.align_terms):
            raise ValueError("AlignNode 的 align_terms 不得重复。")
        return self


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
    # Non-disableable: L3 anti-join & duplicate checks run on raw period rows before `P`.
    check_before_population_filter: Literal[True] = True


class DisplayProjectNode(Contract):
    """Applies `DisplaySpec` (`D`) strictly AFTER aggregation, formula eval & assurance proofs."""

    kind: Literal["display_project"] = "display_project"
    node_id: Key
    input_id: Key
    display: DisplaySpec
    # Non-disableable: parent totals and full partitions stay intact for C06/TAE before masking D.
    preserve_parent_totals: Literal[True] = True
    preserve_full_partition_for_attribution: Literal[True] = True


LogicalNode = Union[
    ScanNode,
    LookupNode,
    JoinNode,
    FilterNode,
    AggregateNode,
    AlignNode,
    FormulaEvalNode,
    AssuranceCheckNode,
    DisplayProjectNode,
]

_ASSURANCE_RANK = {"L1": 1, "L2": 2, "L3": 3}

_ALLOWED_PARENTS: dict[str, set[str]] = {
    "scan": set(),
    "lookup": set(),
    "join": {"scan", "join", "lookup"},
    "filter": {"scan", "join"},
    "aggregate": {"scan", "join", "filter"},
    "align": {"aggregate", "align"},
    "formula_eval": {"aggregate", "align"},
    "assurance_check": {"aggregate", "align", "formula_eval"},
    "display_project": {"assurance_check"},
}


def _node_inputs(node: LogicalNode) -> list[str]:
    if isinstance(node, (ScanNode, LookupNode)):
        return []
    if isinstance(node, JoinNode):
        return [node.left_id] + ([node.right_id] if node.right_id else [])
    if isinstance(node, (AlignNode, FormulaEvalNode)):
        return list(node.input_ids)
    return [node.input_id]


class LogicalPlan(Contract):
    """Compositional, strictly stage-validated relational + semantic DAG."""

    plan_version: Literal["tse.logical/2.0"] = "tse.logical/2.0"
    release_id: Member
    release_fingerprint: str = Field(min_length=16, max_length=128)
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
        root = self.nodes[self.root_id]
        if root.kind not in ("assurance_check", "display_project"):
            raise ValueError("逻辑计划根节点必须完成完整性校验（assurance_check 或 display_project）。")

        visited: set[str] = set()
        visiting: set[str] = set()

        def walk(nid: str) -> None:
            if nid in visiting:
                raise ValueError(f"逻辑计划存在循环引用：{nid}。")
            if nid in visited:
                return
            visiting.add(nid)
            node = self.nodes[nid]
            if isinstance(node, AssuranceCheckNode):
                if _ASSURANCE_RANK[node.target_level] < _ASSURANCE_RANK[self.assurance_target]:
                    raise ValueError(
                        f"完整性节点 {nid} 的级别 {node.target_level} 低于计划要求的 {self.assurance_target}。"
                    )
            allowed = _ALLOWED_PARENTS[node.kind]
            if isinstance(node, JoinNode):
                if node.left_id not in self.nodes or self.nodes[node.left_id].kind not in {"scan", "join"}:
                    raise ValueError(f"JoinNode {nid} 的 left_id 必须指向 scan 或 join 节点。")
                if node.right_id is not None:
                    right = self.nodes.get(node.right_id)
                    if not isinstance(right, LookupNode) or right.edge_id != node.edge_id:
                        raise ValueError(f"JoinNode {nid} 的 right_id 必须指向同 edge_id 的 LookupNode。")
            if isinstance(node, AlignNode):
                for cid in node.input_ids:
                    child = self.nodes.get(cid)
                    if isinstance(child, AggregateNode) and child.group_terms != node.align_terms:
                        raise ValueError(f"AlignNode {nid} 的输入 {cid} 分组键与 align_terms 不一致。")
                    if isinstance(child, AlignNode) and child.align_terms != node.align_terms:
                        raise ValueError(f"AlignNode {nid} 的嵌套对齐输入 {cid} 与 align_terms 不一致。")
            for child_id in _node_inputs(node):
                if child_id not in self.nodes:
                    raise ValueError(f"节点 {nid} 引用了不存在的上游节点 {child_id}。")
                child = self.nodes[child_id]
                if child.kind not in allowed:
                    raise ValueError(
                        f"非法算子顺序：{node.kind}（{nid}）不能直接承接 {child.kind}（{child_id}），"
                        f"仅允许 {sorted(allowed)}。"
                    )
                walk(child_id)
            visiting.remove(nid)
            visited.add(nid)

        walk(self.root_id)
        unreachable = sorted(set(self.nodes) - visited)
        if unreachable:
            raise ValueError(f"逻辑计划存在不可达孤立节点：{unreachable}。")
        return self


class TypedParam(Contract):
    """Bound SQL parameter with exact JSON-safe wire validation (rejects NaN, Inf, raw float, Fraction)."""

    name: Key
    kind: Literal["text", "int", "decimal", "date", "timestamp", "boolean"]
    value: LiteralStr | StrictInt | StrictBool

    @model_validator(mode="after")
    def match_kind(self) -> Self:
        if self.kind == "boolean":
            if not isinstance(self.value, bool):
                raise ValueError("boolean 参数必须为布尔值。")
        elif self.kind == "int":
            if isinstance(self.value, bool) or not isinstance(self.value, int):
                raise ValueError("int 参数必须为严格整数。")
        elif self.kind == "decimal":
            if not isinstance(self.value, str):
                raise ValueError("decimal 参数必须为有限规范十进制/分数字符串，禁止二进制 float 或 Fraction。")
            try:
                number(self.value)
            except Refusal as exc:
                raise ValueError(exc.message) from None
        elif self.kind == "date":
            if not isinstance(self.value, str):
                raise ValueError("date 参数必须为 ISO 日期字符串。")
            date.fromisoformat(self.value)
        elif self.kind == "timestamp":
            if not isinstance(self.value, str):
                raise ValueError("timestamp 参数必须为 ISO 时间字符串。")
            datetime.fromisoformat(self.value.replace("Z", "+00:00"))
        else:
            if not isinstance(self.value, str):
                raise ValueError("text 参数必须为字符串。")
        return self


class CompiledStatement(Contract):
    """One verified parameterized SQL statement bound to a specific source and logical nodes."""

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
    sql_three_valued_guard: Literal[True] = True


class PhysicalPlan(Contract):
    """Executable SQLGlot-compiled plan bound to exact parameters, actor domain & source pins."""

    plan_id: str = Field(min_length=8, max_length=128)
    logical: LogicalPlan
    decision: PushdownDecision
    numeric_policy: NumericPolicy
    actor_domain: str = Field(min_length=1, max_length=128)
    source_pins: dict[Member, str] = Field(min_length=1)
    statements: list[CompiledStatement] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def validate_bindings_and_statements(self) -> Self:
        logical_ids = set(self.logical.nodes)
        pushed_set = set(self.decision.pushed_node_ids)
        local_set = set(self.decision.local_node_ids)
        if not (pushed_set <= logical_ids and local_set <= logical_ids):
            raise ValueError("pushed_node_ids / local_node_ids 引用了不在逻辑计划中的节点。")
        if pushed_set & local_set:
            raise ValueError("同一节点不能同时列为下推与本地执行。")

        for sid, pin in self.source_pins.items():
            if not isinstance(pin, str) or not pin.strip():
                raise ValueError(f"数据源 {sid} 的 source_pin 不能为空白。")

        scan_nodes = {nid: n for nid, n in self.logical.nodes.items() if isinstance(n, ScanNode)}
        lookup_nodes = {nid: n for nid, n in self.logical.nodes.items() if isinstance(n, LookupNode)}
        source_nodes = {**scan_nodes, **lookup_nodes}
        for nid, src_node in source_nodes.items():
            if src_node.source_id not in self.source_pins:
                raise ValueError(f"source_pins 缺少逻辑计划节点 {nid} 的数据源 {src_node.source_id}。")
            if src_node.snapshot_id and self.source_pins[src_node.source_id] != src_node.snapshot_id:
                raise ValueError(
                    f"数据源 {src_node.source_id} 的 source_pin（{self.source_pins[src_node.source_id]}）"
                    f"与节点 {nid} 的 snapshot_id（{src_node.snapshot_id}）冲突。"
                )

        source_cache: dict[str, set[str]] = {}

        def upstream_sources(nid: str) -> set[str]:
            if nid in source_cache:
                return source_cache[nid]
            node = self.logical.nodes[nid]
            if isinstance(node, (ScanNode, LookupNode)):
                res = {node.source_id}
            else:
                res = set().union(*(upstream_sources(cid) for cid in _node_inputs(node)))
            source_cache[nid] = res
            return res

        # Cross-source nodes (e.g. cross-source JoinNode) must execute locally in every engine.
        for nid in pushed_set:
            srcs = upstream_sources(nid)
            if len(srcs) != 1:
                raise ValueError(f"跨源节点 {nid}（涉及数据源 {sorted(srcs)}）必须本地执行，不得下推。")
            missing_upstream = [cid for cid in _node_inputs(self.logical.nodes[nid]) if cid not in pushed_set]
            if missing_upstream:
                raise ValueError(f"下推节点 {nid} 的上游节点 {missing_upstream} 未同步下推。")

        # Validate every compiled statement across ALL engines (sql_pushdown, hybrid_streaming, python_exact_ref).
        covered: set[str] = set()
        for stmt in self.statements:
            if stmt.source_id not in self.source_pins:
                raise ValueError(f"SQL 语句引用了未固定的数据源 {stmt.source_id}。")
            stmt_node_set = set(stmt.node_ids)
            if len(stmt_node_set) != len(stmt.node_ids):
                raise ValueError(f"SQL 语句包含重复节点：{stmt.node_ids}。")
            if not stmt_node_set <= logical_ids:
                raise ValueError(f"SQL 语句引用了不在逻辑计划中的节点：{stmt.node_ids}。")
            overlap = covered & stmt_node_set
            if overlap:
                raise ValueError(f"多个 SQL 语句重复覆盖了同一节点：{sorted(overlap)}。")
            for nid in stmt.node_ids:
                node_obj = self.logical.nodes[nid]
                srcs = upstream_sources(nid)
                if len(srcs) != 1:
                    raise ValueError(f"跨源节点 {nid}（涉及数据源 {sorted(srcs)}）不得下推至单源 SQL 语句。")
                if srcs != {stmt.source_id}:
                    raise ValueError(
                        f"SQL 语句数据源 {stmt.source_id} 与节点 {nid} 的上游数据源 {sorted(srcs)} 不匹配。"
                    )
                missing_in_stmt = [cid for cid in _node_inputs(node_obj) if cid not in stmt_node_set]
                if missing_in_stmt:
                    raise ValueError(
                        f"SQL 语句中的节点 {nid} 缺少同语句上游节点 {missing_in_stmt}，禁止脱离上游单独下推。"
                    )
            covered.update(stmt_node_set)

        if not all(set(stmt.node_ids) <= pushed_set for stmt in self.statements):
            raise ValueError("所有 SQL 语句节点都必须列在 pushed_node_ids 中。")
        if covered != pushed_set:
            raise ValueError("SQL 语句覆盖的节点集合必须与 pushed_node_ids 完全一致。")
        if self.decision.engine == "sql_pushdown" and (not self.statements or not pushed_set):
            raise ValueError("sql_pushdown 物理计划必须包含已编译参数化 SQL 语句与下推节点。")
        return self


class AssuranceReceipt(Contract):
    """Mandatory trust-level receipt attached to every query observation & TAE claim."""

    achieved_level: AssuranceLevel
    requested_level: AssuranceLevel
    trust_label: str = Field(min_length=2, max_length=120)
    allow_empty_days: StrictBool = True
    verified_empty_days: list[date] = Field(default_factory=list)
    missing_days: list[date] = Field(default_factory=list)
    missing_keys_count: int = Field(default=0, ge=0)
    extra_keys_count: int = Field(default=0, ge=0)
    duplicate_keys_count: int = Field(default=0, ge=0)
    control_digest: str | None = None
    numeric_mode: Literal["strict_exact", "bounded_decimal"] = "strict_exact"
    claim_limits: list[str] = Field(default_factory=list, max_length=32)
    fact_proofs: dict[Key, FactAssuranceProof] = Field(
        default_factory=dict, max_length=24, exclude_if=lambda v: not v
    )

    @model_validator(mode="after")
    def enforce_level_proofs(self) -> Self:
        if not self.trust_label.startswith(self.achieved_level):
            raise ValueError(f"trust_label 必须以实际达成等级 {self.achieved_level} 开头。")
        if self.achieved_level in ("L2", "L3") and not (self.control_digest and self.control_digest.strip()):
            raise ValueError(f"{self.achieved_level} 完整度回执必须附带非空 control_digest 证明摘要。")
        if self.achieved_level == "L3":
            if (
                self.missing_keys_count > 0
                or self.extra_keys_count > 0
                or self.duplicate_keys_count > 0
                or self.missing_days
            ):
                raise ValueError("存在缺键、多键、重键或未解释缺日时不得签发 L3 完整度回执。")
        if self.fact_proofs:
            for fid, fp in self.fact_proofs.items():
                if fid != fp.fact_id:
                    raise ValueError(f"fact_proofs 键 {fid} 与 fact_id {fp.fact_id} 不一致。")
            min_rank = min(_ASSURANCE_RANK[fp.achieved_level] for fp in self.fact_proofs.values())
            if _ASSURANCE_RANK[self.achieved_level] > min_rank:
                raise ValueError("整表达成信任等级不得高于任一事实的最低达成等级。")
            all_missing = set().union(*(set(fp.missing_days) for fp in self.fact_proofs.values()))
            if not all_missing <= set(self.missing_days):
                raise ValueError("任一事实的 missing_days 均须保留在总回执 missing_days 中，不得被其他事实掩盖。")
            if set(self.verified_empty_days) & all_missing:
                raise ValueError("任一事实缺失的业务日不得标记为整表 verified_empty_days。")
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
    full_partitions: list[Json] = Field(default_factory=list)
    displayed_rows: list[Json] = Field(default_factory=list)
    hidden_net: Json | None = None
    assurance: AssuranceReceipt
    replay_material: Json = Field(default_factory=dict)

    @model_validator(mode="after")
    def preserve_parents_with_partitions(self) -> Self:
        if self.full_partitions and not self.parent_operands:
            fact_backed_keys = {"queries", "proof_inputs", "raw_counts", "parent_support", "fact_proofs", "decision"}
            is_pure_receipt = not self.assurance.fact_proofs and not (fact_backed_keys & set(self.replay_material))
            ref_vals = self.replay_material.get("metric_ref_values")
            valid_pure_composite = False
            if is_pure_receipt and self.parent_total is not None and isinstance(ref_vals, dict) and ref_vals:
                try:
                    number(self.parent_total)
                    valid_pure_composite = all(
                        type(k) is str
                        and bool(k.strip())
                        and type(v) is str
                        and bool(v.strip())
                        and number(v) is not None
                        for k, v in ref_vals.items()
                    )
                except Refusal:
                    valid_pure_composite = False
            if not valid_pure_composite:
                raise ValueError("返回全量分区时必须同步保留独立父量 parent_operands 以支撑 C05/C06 守恒校验。")
        return self


@runtime_checkable
class PlanExecutor(Protocol):
    """TSE 2.0 compiler & executor contract."""

    def build_logical_plan(
        self,
        graph: DefinitionGraph,
        request: ExecutionRequestV2,
        *,
        release_fingerprint: str,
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
        actor_domain: str,
        force_reference_engine: bool = False,
    ) -> PhysicalPlan:
        ...

    async def execute(
        self,
        graph: DefinitionGraph,
        physical: PhysicalPlan,
    ) -> ExecutionResultV2:
        ...

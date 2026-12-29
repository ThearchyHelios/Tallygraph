"""Contract 1: Unified TSM 2.0 DefinitionGraph IR & Business Glossary.

Eliminates the Manual (`tallygraph/1`) vs Learned (`tallygraph/scoped-2`) split:
- Every metric (authored or learned) compiles to a single `DefinitionGraph`.
- Strictly separates population scope `P`, operand-local scope `U/Q`, and
  post-aggregation display filtering `D` (`implementation.md` §1.1).
- Decouples human/AI-readable business semantics from physical column privacy via
  `BusinessGlossary`, replacing the vacuous `execution_view.py` condition counter.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Protocol, Self, runtime_checkable

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator

from ..contracts import Constraint, Contract, Json, Key, Label, Member, Operation, Period, number
from ..tsm.binding import Calendar, Column, DateKind

FORMAT_V2 = "tallygraph/2"
AssuranceLevel = Literal["L1", "L2", "L3"]
UnequalMonthPolicy = Literal["reject", "calendar_month", "daily_rate"]
ScalarValue = str | StrictInt | StrictBool | float


class NumericPolicy(Contract):
    """Explicit numeric precision contract. Replaces the dead `allow_binary_float` flag."""

    mode: Literal["strict_exact", "bounded_decimal"] = "strict_exact"
    decimal_scale: int | None = Field(default=None, ge=0, le=18)
    rounding: Literal["HALF_UP", "HALF_EVEN"] = "HALF_EVEN"

    @model_validator(mode="after")
    def valid_scale(self) -> Self:
        if self.mode == "bounded_decimal" and self.decimal_scale is None:
            raise ValueError("bounded_decimal 模式必须声明 decimal_scale。")
        if self.mode == "strict_exact" and self.decimal_scale is not None:
            raise ValueError("strict_exact 模式不接受 decimal_scale。")
        return self


class RosterSourceRef(Contract):
    """L3 independent roster reference bound by snapshot/digest — never inline 50k rows."""

    source_id: Member
    table: Member
    snapshot_id: Member | None = None
    day_column: Column
    day_kind: DateKind = "business_date"
    key_columns: list[Column] = Field(min_length=1, max_length=8)
    content_digest: str = Field(default="", max_length=128)
    independent_attested: bool = False


class BatchControlRef(Contract):
    """L2 batch watermark / control-total reference enabling real-time DB & event publishing."""

    source_id: Member
    table: Member | None = None
    watermark_column: Column | None = None
    control_table: Member | None = None
    control_count_column: Column | None = None
    max_lateness_minutes: int = Field(default=0, ge=0, le=43200)


class AssurancePolicy(Contract):
    """Tiered assurance policy (R-A4). High-sensitivity metrics may lock `L3`."""

    minimum_publish_level: AssuranceLevel = "L2"
    allow_empty_days: bool = True
    roster: RosterSourceRef | None = None
    batch_control: BatchControlRef | None = None

    @model_validator(mode="after")
    def check_level_requirements(self) -> Self:
        if self.minimum_publish_level == "L3" and self.roster is None:
            raise ValueError("锁定 L3 发布门槛时必须绑定独立应报清单来源。")
        return self


class GlossaryTerm(Contract):
    """Business-approved logical vocabulary entry decoupled from physical column names."""

    term_id: Key
    display_name: Label
    kind: Literal["dimension", "measure", "attribute", "date", "identity"]
    value_kind: Literal["text", "code", "number", "date", "boolean", "identity"] = "text"
    unit: str = Field(default="", max_length=40)
    business_meaning: str = Field(default="", max_length=500)
    # Optional approved codebook mapping raw values -> human/AI-readable business labels.
    codebook: dict[str, Label] = Field(default_factory=dict, max_length=500)


class BusinessGlossary(Contract):
    """Authoritative business vocabulary for deterministic rendering & AI context."""

    version: str = Field(default="1.0", max_length=32)
    terms: dict[Key, GlossaryTerm] = Field(default_factory=dict, max_length=256)

    def label_of(self, term_id: str) -> str:
        term = self.terms.get(term_id)
        return term.display_name if term else term_id

    def value_label(self, term_id: str, raw_value: Any) -> str:
        term = self.terms.get(term_id)
        if term and str(raw_value) in term.codebook:
            return term.codebook[str(raw_value)]
        return str(raw_value)


LiteralStr = Annotated[str, StringConstraints(strip_whitespace=False)]


class PredicateLeaf(Contract):
    """Typed predicate atom referencing a logical `term_id` (not raw physical SQL)."""

    term_id: Key
    op: Literal["eq", "ne", "gt", "ge", "lt", "le", "in", "not_in", "is_null", "present"]
    values: list[LiteralStr | StrictInt | StrictBool | float] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def arity(self) -> Self:
        if self.op in {"is_null", "present"}:
            ok = not self.values
        elif self.op in {"in", "not_in"}:
            ok = bool(self.values)
        else:
            ok = len(self.values) == 1
        if not ok:
            raise ValueError("谓词原子参数个数与运算符不匹配。")
        return self


class PredicateExpr(Contract):
    """Composable 3-valued boolean expression tree over logical `term_id`s."""

    op: Literal["leaf", "all", "any", "not"]
    leaf: PredicateLeaf | None = None
    children: list[PredicateExpr] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def shape(self) -> Self:
        if self.op == "leaf":
            if self.leaf is None or self.children:
                raise ValueError("leaf 节点必须且只能包含 leaf。")
        elif self.op == "not":
            if self.leaf is not None or len(self.children) != 1:
                raise ValueError("not 节点必须恰好包含 1 个子节点。")
        else:
            if self.leaf is not None or not self.children:
                raise ValueError("all/any 节点必须至少包含 1 个子节点。")
        return self

    def referenced_terms(self) -> set[str]:
        if self.op == "leaf" and self.leaf is not None:
            return {self.leaf.term_id}
        out: set[str] = set()
        for child in self.children:
            out.update(child.referenced_terms())
        return out


class EntityRelation(Contract):
    """G2-ready entity/role edge enabling multi-role joins & temporal SCD-2 lookups."""

    edge_id: Key
    from_fact: Key
    to_table: Member
    to_source_id: Member
    role: Key
    join_keys: list[tuple[Column, Column]] = Field(min_length=1, max_length=8)
    cardinality: Literal["1:1", "N:1", "1:N", "N:M"] = "N:1"
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    valid_from_col: Column | None = None
    valid_to_col: Column | None = None
    known_at_col: Column | None = None


class RuleLayer(Contract):
    """G2/G3-ready rule inheritance & override layer with explicit provenance."""

    layer_id: Key
    priority: int = Field(default=0, ge=-1000, le=1000)
    overrides: list[Key] = Field(default_factory=list, max_length=32)
    effective: Period | None = None
    predicate: PredicateExpr
    provenance_ref: str = Field(default="", max_length=256)


class FactSpec(Contract):
    """Logical fact grain & lifecycle declaration."""

    fact_id: Key
    label: Label
    grain_terms: list[Key] = Field(min_length=1, max_length=8)
    day_term: Key
    revision_mode: Literal["rows", "unique", "latest", "increments", "effective_view"] = "unique"
    missing_group: Literal["unknown", "structural_zero"] = "unknown"
    population: PredicateExpr | None = None


class OperandSpec(Contract):
    """Operand-scoped aggregation input (enables `sum(X, P∧U∧Q)` alongside `sum(X, P)`)."""

    operand_id: Key
    label: Label
    fact_id: Key
    op: Literal["sum", "count", "distinct", "min", "max", "latest", "avg"] = "sum"
    measure_term: Key | None = None
    where: PredicateExpr | None = None
    unit: str = Field(default="", max_length=40)
    missing: Literal["reject", "zero", "skip"] = "reject"
    domain: Literal["signed", "nonnegative", "positive"] = "signed"
    merge_axes: Literal["all", "non_time", "none"] = "all"

    @model_validator(mode="after")
    def valid_measure(self) -> Self:
        if self.op != "count" and self.measure_term is None:
            raise ValueError(f"{self.op} 聚合必须指定 measure_term。")
        return self


class MetricRef(Contract):
    """Cross-metric DAG reference (G3 multi-metric composition seam)."""

    release_id: Member
    object_id: Key
    version: int = Field(ge=1)


class FormulaNode(Contract):
    """Ordered DAG formula node supporting arithmetic & cross-metric references."""

    node_id: Key
    label: Label
    op: Literal["add", "subtract", "multiply", "divide", "constant", "metric_ref"]
    inputs: list[Key] = Field(default_factory=list, max_length=12)
    constant_value: str | None = None
    metric_ref: MetricRef | None = None
    unit: str = Field(default="", max_length=40)
    denominator: Literal["positive", "nonzero"] = "positive"

    @model_validator(mode="after")
    def arity(self) -> Self:
        if self.op == "constant":
            if self.inputs or self.constant_value is None or self.metric_ref is not None:
                raise ValueError("constant 节点只接受 constant_value。")
            number(self.constant_value)
        elif self.op == "metric_ref":
            if self.inputs or self.metric_ref is None or self.constant_value is not None:
                raise ValueError("metric_ref 节点只接受 metric_ref。")
        else:
            if self.constant_value is not None or self.metric_ref is not None or len(self.inputs) < 2:
                raise ValueError("算术公式节点至少需要 2 个输入。")
            if self.op in ("subtract", "divide") and len(self.inputs) != 2:
                raise ValueError("subtract/divide 节点必须恰好有 2 个有序输入。")
        return self


class EvaluationScope(Contract):
    """Shared evaluation context `P` propagated to operands unless overridden."""

    population: PredicateExpr | None = None
    calendar_zone: str = Field(default="UTC", max_length=64)


class DisplaySpec(Contract):
    """Post-aggregation display filter `D` & ordering — NEVER shrinks denominator `P`."""

    filters: list[Constraint] = Field(default_factory=list, max_length=32)
    order_by: Literal["value_desc", "value_asc", "contribution_abs_desc", "member_asc"] = "member_asc"
    limit: int | None = Field(default=None, ge=1, le=10000)


class FactBindingV2(Contract):
    """Physical table/view/external-DB mapping for one logical `FactSpec`."""

    fact_id: Key
    source_id: Member
    table: Member
    snapshot_id: Member | None = None
    day_column: Column
    day_kind: DateKind = "business_date"
    known_at_column: Column | None = None
    revision_column: Column | None = None
    cancelled_column: Column | None = None
    # Maps logical `term_id` -> physical column name.
    term_columns: dict[Key, Column] = Field(default_factory=dict, max_length=256)
    # Physical SQL types recorded from catalog metadata.
    physical_types: dict[Column, str] = Field(default_factory=dict, max_length=256)
    allow_views: bool = True


class PhysicalBindingV2(Contract):
    """Physical binding bundle for a `DefinitionGraph` release."""

    key: Key = "default"
    calendar: Calendar = Field(default_factory=Calendar)
    facts: dict[Key, FactBindingV2] = Field(default_factory=dict, max_length=24)
    relations: dict[Key, EntityRelation] = Field(default_factory=dict, max_length=32)
    readers: list[str] = Field(default_factory=list, max_length=200)
    uses: list[str] = Field(
        default_factory=lambda: ["explore", "workflow", "monitor", "report", "investigation", "restate"]
    )
    basis: str = Field(default="", max_length=500)


class AnalysisPolicyV2(Contract):
    """Unified TAE/C01-C10 capability & comparison policy."""

    entry: Literal["midpoint", "entry_net"] = "midpoint"
    compare: Literal["difference", "percentage_points", "relative"] = "difference"
    unequal_months: UnequalMonthPolicy = "calendar_month"
    direction: Literal["higher", "lower", "neutral"] = "neutral"
    allowed: list[Operation] = Field(default_factory=lambda: [f"C{i:02d}" for i in range(1, 11)])
    max_groups: int = Field(default=5000, ge=1, le=50000)


class DefinitionGraph(Contract):
    """Single-track TSM 2.0 semantic + physical IR replacing Manual & Scoped."""

    format: Literal["tallygraph/2"] = FORMAT_V2
    object_id: Key
    name: Label
    aliases: list[Label] = Field(default_factory=list, max_length=50)
    owner: Label
    unit: str = Field(default="", max_length=40)
    display_format: Literal["number", "percent"] = "number"
    digits: int = Field(default=2, ge=0, le=8)
    glossary: BusinessGlossary
    evaluation_scope: EvaluationScope = Field(default_factory=EvaluationScope)
    facts: dict[Key, FactSpec] = Field(min_length=1, max_length=24)
    operands: dict[Key, OperandSpec] = Field(min_length=1, max_length=64)
    formulas: dict[Key, FormulaNode] = Field(default_factory=dict, max_length=64)
    output: Key
    rule_layers: list[RuleLayer] = Field(default_factory=list, max_length=64)
    assurance: AssurancePolicy = Field(default_factory=AssurancePolicy)
    numeric: NumericPolicy = Field(default_factory=NumericPolicy)
    policy: AnalysisPolicyV2 = Field(default_factory=AnalysisPolicyV2)
    binding: PhysicalBindingV2

    def topological_order(self) -> list[str]:
        ordered: list[str] = []
        visiting: set[str] = set()

        def visit(node_id: str) -> None:
            if node_id in visiting or len(visiting) > 32:
                raise ValueError(f"计算图节点 {node_id} 存在循环或超过 32 层。")
            if node_id in ordered:
                return
            if node_id in self.formulas:
                visiting.add(node_id)
                for child in self.formulas[node_id].inputs:
                    visit(child)
                visiting.remove(node_id)
            elif node_id not in self.operands:
                raise ValueError(f"找不到计算节点 {node_id}。")
            ordered.append(node_id)

        visit(self.output)
        return ordered

    def is_linear_additive(self, node_id: str) -> bool:
        """True for sum/count operands and add/subtract linear combinations of them (R-A7)."""
        if node_id in self.operands:
            op = self.operands[node_id]
            return op.op in ("sum", "count") and op.merge_axes == "all"
        node = self.formulas.get(node_id)
        if node and node.op in ("add", "subtract"):
            return all(self.is_linear_additive(child) for child in node.inputs)
        return False

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        if set(self.operands) & set(self.formulas):
            raise ValueError("operands 与 formulas 节点标识不能重复。")
        reachable = set(self.topological_order())
        if reachable != set(self.operands) | set(self.formulas):
            raise ValueError("存在未连接至 output 的游离计算节点。")
        for op in self.operands.values():
            if op.fact_id not in self.facts:
                raise ValueError(f"操作数 {op.operand_id} 引用了未知事实 {op.fact_id}。")
            if op.measure_term and op.measure_term not in self.glossary.terms:
                raise ValueError(f"操作数 {op.operand_id} 的 measure_term 未在词汇表登记。")
            if op.where and not op.where.referenced_terms() <= set(self.glossary.terms):
                raise ValueError(f"操作数 {op.operand_id} 的 where 条件引用了未登记词汇。")
        if self.evaluation_scope.population:
            if not self.evaluation_scope.population.referenced_terms() <= set(self.glossary.terms):
                raise ValueError("总体条件引用了未在词汇表登记的逻辑字段。")
        for fid, fact in self.facts.items():
            if fid not in self.binding.facts:
                raise ValueError(f"事实 {fid} 缺少物理绑定。")
            if fact.day_term not in self.glossary.terms:
                raise ValueError(f"事实 {fid} 的 day_term 未在词汇表登记。")
            if not set(fact.grain_terms) <= set(self.glossary.terms):
                raise ValueError(f"事实 {fid} 的 grain_terms 未在词汇表登记。")
        return self


@runtime_checkable
class GlossaryRenderer(Protocol):
    """Deterministic business-language renderer replacing `execution_view.py`."""

    def render_definition(self, graph: DefinitionGraph) -> tuple[str, str]:
        """Return `(business_description, population_summary)` with zero physical column leaks."""
        ...

    def render_diff(self, before: DefinitionGraph, after: DefinitionGraph) -> str:
        """Render exact semantic diff between two revisions for restatement & review."""
        ...

    def render_predicate(self, expr: PredicateExpr | None, glossary: BusinessGlossary) -> str:
        """Render a logical predicate tree using approved glossary terms & codebooks."""
        ...


@runtime_checkable
class LegacyDecoder(Protocol):
    """Read-only compatibility bridge for historical `tallygraph/1` and `tallygraph/scoped-2`."""

    def can_decode(self, payload: Json) -> bool:
        ...

    def to_definition_graph(self, payload: Json) -> DefinitionGraph:
        ...

"""Contract 1: Unified TSM 2.0 DefinitionGraph IR & Business Glossary (R1 Phase 0.2 hardened).

All R1 P0 invariants enforced:
- Draft/explore (`lifecycle="draft_explore"`) cleanly separated from `published` (L2/L3 floor).
- Scalar releases carry pinned `WorkflowBindingV2` (or legacy manifest via `ReleaseWrapperV2`).
- Ordered multiplicative ratio equivalence (`powers[output] == {n: 1, d: -1}` rejects reversed `den/num`).
- Recursive unit propagation catches nested `(kg+kg) - (CNY+CNY)` mismatches.
- Single explicit calendar enforced (`evaluation_scope.calendar_zone == binding.calendar.zone`).
- Per-fact dated L2 controls & pinned independent L3 roster snapshots (`source_id` & `snapshot_id` disjoint).
"""
from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal, Protocol, Self, runtime_checkable

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator

from ..contracts import Constraint, Contract, Json, Key, Label, Member, Operation, Period, Purpose, Refusal, number
from ..tsm.binding import Calendar, Column, DateKind

FORMAT_V2 = "tallygraph/2"
AssuranceLevel = Literal["L1", "L2", "L3"]
PublishAssuranceLevel = Literal["L2", "L3"]
UnequalMonthPolicy = Literal["reject", "calendar_month", "daily_rate"]
LiteralStr = Annotated[str, StringConstraints(strip_whitespace=False)]
_ASSURANCE_RANK = {"L1": 1, "L2": 2, "L3": 3}
_BINARY_FLOAT_RE = re.compile(r"\b(?:FLOAT|REAL|DOUBLE|FLOAT4|FLOAT8|BINARY_FLOAT|BINARY_DOUBLE)\b", re.I)
_MAX_PREDICATE_DEPTH = 12
_MAX_PREDICATE_NODES = 128


class NumericPolicy(Contract):
    """Explicit numeric precision contract. Replaces the dead `allow_binary_float` flag."""

    mode: Literal["strict_exact", "bounded_decimal"] = "strict_exact"
    decimal_scale: int | None = Field(default=None, ge=0, le=18)
    rounding: Literal["HALF_UP", "HALF_EVEN"] = "HALF_EVEN"
    rounding_stage: Literal["ingest_before_filter"] = "ingest_before_filter"

    @model_validator(mode="after")
    def valid_scale(self) -> Self:
        if self.mode == "bounded_decimal" and self.decimal_scale is None:
            raise ValueError("bounded_decimal 模式必须声明 decimal_scale。")
        if self.mode == "strict_exact" and self.decimal_scale is not None:
            raise ValueError("strict_exact 模式不接受 decimal_scale。")
        return self


class RosterSourceRef(Contract):
    """Per-fact L3 independent pinned roster bound by snapshot, digest & ordered grain keys."""

    fact_id: Key
    source_id: Member
    table: Member
    snapshot_id: Member
    day_column: Column
    day_kind: DateKind = "business_date"
    key_columns: list[Column] = Field(min_length=1, max_length=8)
    content_digest: str = Field(min_length=16, max_length=128)
    independent_attested: StrictBool = False

    @model_validator(mode="after")
    def unique_ordered_keys(self) -> Self:
        if len(set(self.key_columns)) != len(self.key_columns) or self.day_column in self.key_columns:
            raise ValueError("应报清单业务键不得重复或包含日期列。")
        return self


class BatchControlRef(Contract):
    """Per-fact L2 closed watermark or dated control-total proof (never proof-free or undated)."""

    source_id: Member
    fact_id: Key
    table: Member | None = None
    watermark_column: Column | None = None
    watermark_closed_at_col: Column | None = None
    control_table: Member | None = None
    control_day_column: Column | None = None
    control_count_column: Column | None = None
    max_lateness_minutes: int = Field(default=0, ge=0, le=43200)

    @model_validator(mode="after")
    def requires_concrete_proof(self) -> Self:
        has_watermark = bool(self.watermark_column)
        has_dated_control = bool(self.control_table and self.control_day_column and self.control_count_column)
        if not (has_watermark or has_dated_control):
            raise ValueError("L2 批次控制必须绑定闭合水位列或按日分区的控制总数表（含 control_day_column）。")
        return self


class AssurancePolicy(Contract):
    """Tiered assurance policy (R-A4). L1 is explore-only and never publishable."""

    enterprise_floor: PublishAssuranceLevel = "L2"
    minimum_publish_level: PublishAssuranceLevel = "L2"
    allow_empty_days: StrictBool = True
    roster: RosterSourceRef | None = None
    rosters: list[RosterSourceRef] = Field(default_factory=list, max_length=24)
    batch_controls: list[BatchControlRef] = Field(default_factory=list, max_length=24)

    def effective_rosters(self) -> list[RosterSourceRef]:
        return ([self.roster] if self.roster is not None else []) + list(self.rosters)

    @model_validator(mode="after")
    def check_floor(self) -> Self:
        if _ASSURANCE_RANK[self.minimum_publish_level] < _ASSURANCE_RANK[self.enterprise_floor]:
            raise ValueError("指标发布门槛不得低于企业安全底线。")
        seen_facts: set[str] = set()
        for r in self.effective_rosters():
            if r.fact_id in seen_facts:
                raise ValueError(f"事实 {r.fact_id} 存在重复的 L3 应报清单绑定。")
            seen_facts.add(r.fact_id)
        return self


class GlossaryTerm(Contract):
    """Business-approved logical vocabulary entry decoupled from physical column names."""

    term_id: Key
    display_name: Label
    kind: Literal["dimension", "measure", "attribute", "date", "identity"]
    value_kind: Literal["text", "code", "number", "date", "boolean", "identity"] = "text"
    unit: str = Field(default="", max_length=40)
    business_meaning: str = Field(default="", max_length=500)
    codebook: dict[LiteralStr, Label] = Field(default_factory=dict, max_length=500)


class BusinessGlossary(Contract):
    """Authoritative business vocabulary for deterministic rendering & AI context."""

    version: str = Field(default="1.0", max_length=32)
    terms: dict[Key, GlossaryTerm] = Field(default_factory=dict, max_length=256)

    @model_validator(mode="after")
    def matching_keys(self) -> Self:
        for key, term in self.terms.items():
            if key != term.term_id:
                raise ValueError(f"词汇键 {key} 与 term_id {term.term_id} 不一致。")
        return self

    def label_of(self, term_id: str) -> str:
        term = self.terms.get(term_id)
        return term.display_name if term else term_id

    def value_label(self, term_id: str, raw_value: Any) -> str:
        term = self.terms.get(term_id)
        if term and isinstance(raw_value, str) and raw_value in term.codebook:
            return term.codebook[raw_value]
        if term and str(raw_value) in term.codebook:
            return term.codebook[str(raw_value)]
        return str(raw_value)


class PredicateLeaf(Contract):
    """Typed predicate atom over logical `term_id`. Exact canonical literals only (NO float)."""

    term_id: Key
    op: Literal["eq", "ne", "gt", "ge", "lt", "le", "in", "not_in", "is_null", "present"]
    values: list[LiteralStr | StrictInt | StrictBool] = Field(default_factory=list, max_length=500)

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
    """Composable bounded 3-valued boolean tree over logical `term_id`s."""

    op: Literal["leaf", "all", "any", "not"]
    leaf: PredicateLeaf | None = None
    children: list[PredicateExpr] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def shape_and_bounds(self) -> Self:
        if self.op == "leaf":
            if self.leaf is None or self.children:
                raise ValueError("leaf 节点必须且只能包含 leaf。")
        elif self.op == "not":
            if self.leaf is not None or len(self.children) != 1:
                raise ValueError("not 节点必须恰好包含 1 个子节点。")
        else:
            if self.leaf is not None or not self.children:
                raise ValueError("all/any 节点必须至少包含 1 个子节点。")

        node_count = 0

        def walk(node: PredicateExpr, depth: int) -> None:
            nonlocal node_count
            node_count += 1
            if depth > _MAX_PREDICATE_DEPTH or node_count > _MAX_PREDICATE_NODES:
                raise ValueError("谓词树超过最大深度（12）或最大节点数（128）。")
            for ch in node.children:
                walk(ch, depth + 1)

        walk(self, 1)
        return self

    def referenced_terms(self) -> set[str]:
        if self.op == "leaf" and self.leaf is not None:
            return {self.leaf.term_id}
        out: set[str] = set()
        for child in self.children:
            out.update(child.referenced_terms())
        return out

    def leaves(self) -> list[PredicateLeaf]:
        if self.op == "leaf" and self.leaf is not None:
            return [self.leaf]
        out: list[PredicateLeaf] = []
        for child in self.children:
            out.extend(child.leaves())
        return out


class EntityRelation(Contract):
    """G2-ready entity/role edge enabling multi-role joins & temporal SCD-2 / as_of lookups.

    Temporal semantics (frozen Phase 2):
    - `fact_day`: evaluate SCD-2 `[valid_from, valid_to)` at the fact row's business day (`day_term`).
    - `period_end`: evaluate SCD-2 at the last included business day (`period.end - 1 day`) in `binding.calendar.zone`.
    - `as_of_date`: project timezone-aware `as_of` via `binding.calendar` (`zone` + `cutoff`) to its business date
      and filter `known_at <= as_of` before revision/cancel closure and half-open interval lookup.
    - Bi-temporal SCD-2 closure order: `known_at <= as_of` -> unique latest revision per `(join_keys_right, valid_from_col)`
      (ties fail closed) -> exclude `cancelled_col` -> half-open `[valid_from, valid_to)` lookup.
    """

    edge_id: Key
    from_fact: Key
    to_table: Member
    to_source_id: Member
    role: Key
    join_keys: list[tuple[Column, Column]] = Field(min_length=1, max_length=8)
    cardinality: Literal["1:1", "N:1", "1:N", "N:M"] = "N:1"
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = Field(
        default="fact_day", exclude_if=lambda v: v == "fact_day"
    )
    valid_from_col: Column | None = None
    valid_to_col: Column | None = None
    valid_time_kind: Literal["date", "timestamp"] = Field(default="date", exclude_if=lambda v: v == "date")
    known_at_col: Column | None = None
    revision_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    cancelled_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    unmatched_policy: Literal["allow_null", "reject", "unknown_member"] = Field(
        default="allow_null", exclude_if=lambda v: v == "allow_null"
    )
    snapshot_id: Member | None = Field(default=None, exclude_if=lambda v: v is None)
    physical_types: dict[Column, str] = Field(default_factory=dict, max_length=128, exclude_if=lambda v: not v)
    exposed_terms: dict[Key, Column] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def temporal_columns(self) -> Self:
        left_cols = [a for a, _ in self.join_keys]
        right_cols = [b for _, b in self.join_keys]
        if len(set(left_cols)) != len(left_cols) or len(set(right_cols)) != len(right_cols):
            raise ValueError("关联键列在来源侧或目标侧均不得重复。")
        if self.temporal_mode != "static":
            if not self.exposed_terms:
                raise ValueError(f"{self.temporal_mode} 时态关联必须至少暴露 1 个逻辑词条 exposed_terms。")
            if self.cardinality not in ("1:1", "N:1"):
                raise ValueError(f"{self.temporal_mode} 时态关联只允许无扇出的 1:1 或 N:1 基数。")
        if self.temporal_mode == "scd2_interval":
            if not (self.valid_from_col and self.valid_to_col):
                raise ValueError("scd2_interval 时态关系必须声明 valid_from_col 与 valid_to_col。")
            if self.valid_from_col == self.valid_to_col:
                raise ValueError("scd2_interval 的 valid_from_col 与 valid_to_col 不得相同。")
            if self.temporal_anchor == "as_of_date" and not self.known_at_col:
                raise ValueError("temporal_anchor='as_of_date' 必须声明维度表的 known_at_col。")
        elif self.temporal_anchor != "fact_day":
            raise ValueError("仅 scd2_interval 时态关系支持自定义 temporal_anchor（period_end / as_of_date）。")
        if self.temporal_mode == "as_of":
            if not self.known_at_col:
                raise ValueError("as_of 时态关系必须声明 known_at_col。")
            if self.revision_col and self.revision_col == self.known_at_col:
                raise ValueError("as_of 时态关系的 revision_col 不得与 known_at_col 相同。")
        meta_cols = [c for c in (self.valid_from_col, self.valid_to_col, self.known_at_col, self.revision_col, self.cancelled_col) if c]
        if len(set(meta_cols)) != len(meta_cols):
            raise ValueError("时态/修订/撤销控制列不得彼此复用同一物理列。")
        return self


class RuleLayer(Contract):
    """G2/G3-ready rule inheritance & override layer with explicit provenance and subdomain scope.

    3-valued truth semantics (frozen Phase 2, `implementation.md` §2.4):
    - `applies_to` is guarded with TRUE-only semantics (`applies_to IS TRUE`; FALSE/UNKNOWN retains parent).
    - `effect='require'`: on `applies_to IS TRUE`, row passes iff `predicate IS TRUE`.
    - `effect='exclude'`: on `applies_to IS TRUE AND predicate IS TRUE`, row is excluded.
    - `effect='include'`: must list ancestor layer(s) in `overrides`; replaces overridden ancestors on
      `applies_to IS TRUE` (passing when `predicate IS TRUE`), retaining parent outside `applies_to`.
    """

    layer_id: Key
    priority: int = Field(default=0, ge=-1000, le=1000)
    overrides: list[Key] = Field(default_factory=list, max_length=32)
    effective: Period | None = None
    target_scope: Key = Field(default="population", exclude_if=lambda v: v == "population")
    applies_to: PredicateExpr | None = Field(default=None, exclude_if=lambda v: v is None)
    effect: Literal["require", "include", "exclude"] = Field(
        default="require", exclude_if=lambda v: v == "require"
    )
    predicate: PredicateExpr
    provenance_ref: str = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def no_self_override(self) -> Self:
        if self.layer_id in self.overrides:
            raise ValueError("规则层不能覆盖自身。")
        if len(set(self.overrides)) != len(self.overrides):
            raise ValueError("规则层 overrides 不得包含重复目标。")
        if self.effect == "include" and not self.overrides:
            raise ValueError("effect='include' 的规则层必须在 overrides 中显式指定被覆盖的父规则层。")
        return self


class FactSpec(Contract):
    """Logical fact grain & lifecycle declaration."""

    fact_id: Key
    label: Label
    grain_terms: list[Key] = Field(min_length=1, max_length=8)
    day_term: Key
    revision_mode: Literal["rows", "unique", "latest", "increments", "effective_view"] = "unique"
    moved_day_policy: Literal["day_scoped", "reject_moved_day"] = Field(
        default="day_scoped", exclude_if=lambda v: v == "day_scoped"
    )
    missing_group: Literal["unknown", "structural_zero"] = "unknown"
    population: PredicateExpr | None = None

    @model_validator(mode="after")
    def unique_grain(self) -> Self:
        if len(set(self.grain_terms)) != len(self.grain_terms) or self.day_term in self.grain_terms:
            raise ValueError("grain_terms 不得重复或包含 day_term。")
        return self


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
    """Cross-metric DAG reference pinned to an immutable release revision."""

    release_id: Member
    object_id: Key
    version: StrictInt = Field(ge=1)
    fingerprint: str = Field(min_length=16, max_length=128)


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
            try:
                number(self.constant_value)
            except Refusal as exc:
                raise ValueError(exc.message) from None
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
    calendar_zone: str = Field(default_factory=lambda: Calendar().zone, max_length=64)


class DisplaySpec(Contract):
    """Post-attribution display mask `D` & ordering — NEVER shrinks parent `P` or C06 proofs."""

    filters: list[Constraint] = Field(default_factory=list, max_length=32)
    order_by: Literal["value_desc", "value_asc", "contribution_abs_desc", "member_asc"] = "member_asc"
    limit: int | None = Field(default=None, ge=1, le=10000)
    include_hidden_summary: StrictBool = True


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
    effective_view_proof: str = Field(default="", max_length=300)
    term_columns: dict[Key, Column] = Field(min_length=1, max_length=256)
    physical_types: dict[Column, str] = Field(default_factory=dict, max_length=256)
    allow_views: StrictBool = True


class WorkflowBindingV2(Contract):
    """Pinned native workflow binding for scalar-only releases (R1 P0)."""

    workflow_id: Member
    publication_event_id: Member
    graph_version: int = Field(ge=1)
    manifest_digest: str = Field(min_length=16, max_length=128)
    output_name: Key
    start_input: Key
    end_input: Key | None = None
    end_inclusive: StrictBool = False
    fixed_inputs: dict[Key, Any] = Field(default_factory=dict)
    filter_inputs: dict[Key, Key] = Field(default_factory=dict)


class PhysicalBindingV2(Contract):
    """Physical binding bundle for a `DefinitionGraph` release."""

    key: Key = "default"
    calendar: Calendar = Field(default_factory=Calendar)
    facts: dict[Key, FactBindingV2] = Field(default_factory=dict, max_length=24)
    relations: dict[Key, EntityRelation] = Field(default_factory=dict, max_length=32)
    workflow: WorkflowBindingV2 | None = None
    readers: list[str] = Field(default_factory=list, max_length=200)
    reader_groups: list[str] = Field(default_factory=list, max_length=100)
    uses: list[Purpose] = Field(
        default_factory=lambda: ["explore", "workflow", "monitor", "report", "investigation", "restate"]
    )
    basis: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def matching_binding_keys(self) -> Self:
        for fid, fb in self.facts.items():
            if fid != fb.fact_id:
                raise ValueError(f"绑定键 {fid} 与 fact_id {fb.fact_id} 不一致。")
        for eid, rel in self.relations.items():
            if eid != rel.edge_id:
                raise ValueError(f"关系键 {eid} 与 edge_id {rel.edge_id} 不一致。")
        return self


class AnalysisPolicyV2(Contract):
    """Unified TAE/C01-C10 capability & comparison policy."""

    entry: Literal["midpoint", "entry_net"] = "midpoint"
    compare: Literal["difference", "percentage_points", "relative"] = "difference"
    unequal_months: UnequalMonthPolicy = "calendar_month"
    direction: Literal["higher", "lower", "neutral"] = "neutral"
    ratio: tuple[Key, Key] | None = None
    min_group_size: int = Field(default=1, ge=1, le=100000)
    allowed: list[Operation] = Field(default_factory=lambda: [f"C{i:02d}" for i in range(1, 11)])
    max_groups: int = Field(default=5000, ge=1, le=50000)


def _validate_literal_domain(leaf: PredicateLeaf, term: GlossaryTerm) -> None:
    if leaf.op in {"is_null", "present"}:
        return
    if term.value_kind in ("text", "code", "identity") and leaf.op in {"gt", "ge", "lt", "le"}:
        raise ValueError(f"无序字段 {term.term_id}（{term.value_kind}）不支持顺序比较 {leaf.op}。")
    for raw in leaf.values:
        if term.value_kind == "boolean":
            if not isinstance(raw, bool):
                raise ValueError(f"布尔字段 {term.term_id} 只接受布尔字面量。")
        elif term.value_kind == "number":
            if isinstance(raw, bool):
                raise ValueError(f"数值字段 {term.term_id} 不接受布尔字面量。")
            try:
                number(raw)
            except Refusal as exc:
                raise ValueError(exc.message) from None
        elif term.value_kind == "date":
            if not isinstance(raw, str):
                raise ValueError(f"日期字段 {term.term_id} 须使用 ISO 日期字符串。")
            try:
                date.fromisoformat(raw)
            except ValueError as exc:
                raise ValueError(f"日期字段 {term.term_id} 的值 {raw!r} 不是合法 ISO 日期。") from exc
        else:
            if not isinstance(raw, str):
                raise ValueError(f"文本/编码字段 {term.term_id} 只接受字符串字面量。")


class DefinitionGraph(Contract):
    """Single-track TSM 2.0 semantic + physical IR replacing Manual, Scoped & Scalar."""

    format: Literal["tallygraph/2"] = FORMAT_V2
    lifecycle: Literal["draft_explore", "published"] = "published"
    object_id: Key
    name: Label
    aliases: list[Label] = Field(default_factory=list, max_length=50)
    owner: Label
    space_id: str = Field(default="workspace", min_length=1, max_length=96)
    unit: str = Field(default="", max_length=40)
    display_format: Literal["number", "percent"] = "number"
    digits: int = Field(default=2, ge=0, le=8)
    scalar_only: StrictBool = False
    glossary: BusinessGlossary
    evaluation_scope: EvaluationScope = Field(default_factory=EvaluationScope)
    facts: dict[Key, FactSpec] = Field(default_factory=dict, max_length=24)
    operands: dict[Key, OperandSpec] = Field(default_factory=dict, max_length=64)
    formulas: dict[Key, FormulaNode] = Field(default_factory=dict, max_length=64)
    output: Key
    rule_layers: list[RuleLayer] = Field(default_factory=list, max_length=64)
    assurance: AssurancePolicy = Field(default_factory=AssurancePolicy)
    numeric: NumericPolicy = Field(default_factory=NumericPolicy)
    policy: AnalysisPolicyV2 = Field(default_factory=AnalysisPolicyV2)
    binding: PhysicalBindingV2
    provenance: Json = Field(default_factory=dict)

    def topological_order(self) -> list[str]:
        if self.scalar_only:
            return [self.output]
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

    def inferred_units(self) -> dict[str, str]:
        """Propagate and verify exact units across all operands and nested formulas (R1 P0)."""
        units: dict[str, str] = {}
        deferred: set[str] = set()
        for nid in self.topological_order():
            if nid in self.operands:
                op = self.operands[nid]
                units[nid] = op.unit or (self.glossary.terms[op.measure_term].unit if op.measure_term else "")
                continue
            fnode = self.formulas[nid]
            if fnode.op == "metric_ref":
                units[nid] = fnode.unit
                if not fnode.unit:
                    deferred.add(nid)
            elif fnode.op in ("add", "subtract"):
                has_deferred_ref = any(c in deferred for c in fnode.inputs)
                child_units = {units[c] for c in fnode.inputs}
                if has_deferred_ref:
                    declared = {u for u in child_units if u}
                    if len(declared) > 1:
                        raise ValueError(f"公式 {nid} 不能直接加减不同单位（{sorted(declared)}）。")
                    inferred = next(iter(declared), "")
                else:
                    if len(child_units) > 1:
                        raise ValueError(f"公式 {nid} 不能直接加减不同单位（{sorted(child_units)}）。")
                    inferred = next(iter(child_units))
                if fnode.unit and inferred and fnode.unit != inferred:
                    raise ValueError(f"公式 {nid} 声明单位 {fnode.unit} 与输入推导单位 {inferred} 不一致。")
                units[nid] = fnode.unit or inferred
                if not units[nid] and has_deferred_ref:
                    deferred.add(nid)
            else:
                units[nid] = fnode.unit
                if not fnode.unit and any(c in deferred for c in fnode.inputs):
                    deferred.add(nid)
        return units

    def is_linear_additive(self, node_id: str) -> bool:
        """Memoized check: sum/count operands and unit-compatible add/subtract combinations."""
        if self.scalar_only:
            return False
        units = self.inferred_units()
        memo: dict[str, bool] = {}

        def check(nid: str) -> bool:
            if nid in memo:
                return memo[nid]
            if nid in self.operands:
                op = self.operands[nid]
                res = op.op in ("sum", "count") and op.merge_axes == "all"
            else:
                node = self.formulas.get(nid)
                if node and node.op in ("add", "subtract"):
                    res = all(check(c) for c in node.inputs) and len({units[c] for c in node.inputs}) <= 1
                else:
                    res = False
            memo[nid] = res
            return res

        return check(node_id)

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        if "C01" not in self.policy.allowed:
            raise ValueError("可执行发布至少须允许 C01 读取。")
        if self.policy.compare == "percentage_points" and self.display_format != "percent":
            raise ValueError("percentage_points 比较要求 percent 显示口径。")
        # Single explicit calendar across scope and physical binding (R1 P0)
        if self.evaluation_scope.calendar_zone != self.binding.calendar.zone:
            raise ValueError(
                f"评估时区 {self.evaluation_scope.calendar_zone} 与物理日历时区 {self.binding.calendar.zone} 不一致。"
            )

        if self.scalar_only:
            if self.facts or self.operands or self.formulas or self.policy.ratio:
                raise ValueError("纯标量定义不得声明 facts/operands/formulas/ratio。")
            if self.lifecycle == "published" and self.binding.workflow is None:
                raise ValueError("已发布的纯标量定义必须绑定固定工作流 WorkflowBindingV2。")
            return self

        has_metric_ref = any(f.op == "metric_ref" for f in self.formulas.values())
        if not self.facts or not self.operands:
            if not (has_metric_ref and not self.facts and not self.operands):
                raise ValueError("非标量定义必须至少包含 1 个 fact 与 1 个 operand。")
        if has_metric_ref and not self.facts:
            if self.rule_layers:
                raise ValueError("纯跨指标组合定义不得挂载局部 rule_layers，规则层须保留在子指标中。")
            if self.binding.facts or self.binding.relations:
                raise ValueError("纯跨指标组合定义不得包含未使用的物理事实或关系绑定。")
            if self.binding.workflow is not None:
                raise ValueError("纯跨指标组合定义不得绑定工作流 WorkflowBindingV2。")
            if self.evaluation_scope.population is not None:
                raise ValueError("纯跨指标组合定义不得挂载局部总体筛选 evaluation_scope.population。")

        # 1. Exact dict key == embedded id checks
        for fid, fact in self.facts.items():
            if fid != fact.fact_id:
                raise ValueError(f"事实键 {fid} 与 fact_id {fact.fact_id} 不一致。")
        for oid, op in self.operands.items():
            if oid != op.operand_id:
                raise ValueError(f"操作数键 {oid} 与 operand_id {op.operand_id} 不一致。")
        for nid, fnode in self.formulas.items():
            if nid != fnode.node_id:
                raise ValueError(f"公式键 {nid} 与 node_id {fnode.node_id} 不一致。")

        if "population" in self.operands:
            raise ValueError("操作数标识不得使用保留关键字 'population'。")
        if set(self.operands) & set(self.formulas):
            raise ValueError("operands 与 formulas 节点标识不能重复。")
        order = self.topological_order()
        if set(order) != set(self.operands) | set(self.formulas):
            raise ValueError("存在未连接至 output 的游离计算节点。")

        # 2. Validate operands & recursive units & ordered ratio equivalence
        for op in self.operands.values():
            if op.fact_id not in self.facts:
                raise ValueError(f"操作数 {op.operand_id} 引用了未知事实 {op.fact_id}。")
            if op.measure_term:
                if op.measure_term not in self.glossary.terms:
                    raise ValueError(f"操作数 {op.operand_id} 的 measure_term 未在词汇表登记。")
                if self.glossary.terms[op.measure_term].value_kind != "number" and op.op in ("sum", "avg"):
                    raise ValueError(f"操作数 {op.operand_id} 的 {op.op} 要求数值类型字段。")

        self.inferred_units()

        for nid, fnode in self.formulas.items():
            if fnode.op == "metric_ref" and fnode.metric_ref and fnode.metric_ref.object_id == self.object_id:
                raise ValueError("跨指标引用禁止自循环引用自身 object_id。")

        if self.policy.ratio:
            n, d = self.policy.ratio
            if n == d or not (self.is_linear_additive(n) and self.is_linear_additive(d)):
                raise ValueError("比率策略的分子、分母必须为不同且可加的节点。")
            # Prove ordered multiplicative identity (rejects reversed den/num for num/den!)
            powers: dict[str, dict[str, int]] = {}
            for key in order:
                if key in (n, d) or key in self.operands:
                    powers[key] = {key: 1}
                    continue
                fnode = self.formulas[key]
                if fnode.op not in ("multiply", "divide"):
                    raise ValueError("不能证明该公式等价于指定有序比率。")
                row: dict[str, int] = {}
                for idx, child in enumerate(fnode.inputs):
                    sign = -1 if idx and fnode.op == "divide" else 1
                    for k, p in powers[child].items():
                        row[k] = row.get(k, 0) + sign * p
                powers[key] = {k: v for k, v in row.items() if v}
            if powers[self.output] != {n: 1, d: -1}:
                raise ValueError(f"指定有序比率 ({n}/{d}) 与公式输出 {self.output} 不等价。")

        # 3. Validate all predicate expressions & acyclic rule layers
        all_exprs: list[PredicateExpr] = []
        if self.evaluation_scope.population:
            all_exprs.append(self.evaluation_scope.population)
        for fact in self.facts.values():
            if fact.population:
                all_exprs.append(fact.population)
        for op in self.operands.values():
            if op.where:
                all_exprs.append(op.where)

        layer_map: dict[str, RuleLayer] = {}
        for layer in self.rule_layers:
            if layer.layer_id in layer_map:
                raise ValueError(f"重复规则层标识 {layer.layer_id}。")
            if layer.target_scope != "population" and layer.target_scope not in self.operands:
                raise ValueError(f"规则层 {layer.layer_id} 的 target_scope {layer.target_scope} 不存在。")
            layer_map[layer.layer_id] = layer
            if layer.applies_to is not None:
                all_exprs.append(layer.applies_to)
            all_exprs.append(layer.predicate)
        visiting_layers: set[str] = set()
        visited_layers: set[str] = set()

        def visit_layer(lid: str) -> None:
            if lid in visiting_layers:
                raise ValueError(f"规则层覆盖存在循环：{lid}。")
            if lid in visited_layers:
                return
            visiting_layers.add(lid)
            for target in layer_map[lid].overrides:
                if target not in layer_map:
                    raise ValueError(f"规则层 {lid} 覆盖了不存在的层 {target}。")
                if layer_map[target].target_scope != layer_map[lid].target_scope:
                    raise ValueError(
                        f"规则层 {lid}（{layer_map[lid].target_scope}）不得跨作用域覆盖 "
                        f"{target}（{layer_map[target].target_scope}）。"
                    )
                visit_layer(target)
            visiting_layers.remove(lid)
            visited_layers.add(lid)

        for lid in layer_map:
            visit_layer(lid)

        for expr in all_exprs:
            for leaf in expr.leaves():
                if leaf.term_id not in self.glossary.terms:
                    raise ValueError(f"谓词引用了未在词汇表登记的逻辑字段 {leaf.term_id}。")
                _validate_literal_domain(leaf, self.glossary.terms[leaf.term_id])

        # 4. Validate physical bindings, term coverage, revision columns, and strict_exact floats
        relation_terms_by_fact: dict[str, set[str]] = {fid: set() for fid in self.facts}
        for rel in self.binding.relations.values():
            if rel.from_fact not in self.facts:
                raise ValueError(f"关系边 {rel.edge_id} 引用了未知事实 {rel.from_fact}。")
            unknown_exposed = sorted(set(rel.exposed_terms) - set(self.glossary.terms))
            if unknown_exposed:
                raise ValueError(f"关系边 {rel.edge_id} 暴露了未在词汇表登记的逻辑字段：{unknown_exposed}。")
            dup_rel = sorted(set(rel.exposed_terms) & relation_terms_by_fact[rel.from_fact])
            if dup_rel:
                raise ValueError(f"事实 {rel.from_fact} 存在多条关系边重复暴露同一逻辑字段：{dup_rel}。")
            relation_terms_by_fact[rel.from_fact].update(rel.exposed_terms.keys())
            if self.numeric.mode == "strict_exact":
                for col, sql_type in rel.physical_types.items():
                    if _BINARY_FLOAT_RE.search(sql_type):
                        raise ValueError(
                            f"strict_exact 模式禁止在关系边 {rel.edge_id} 绑定二进制浮点列 {col}（{sql_type}）；"
                            "请切换为 bounded_decimal 并声明 decimal_scale。"
                        )

        for fid, fact in self.facts.items():
            if fid not in self.binding.facts:
                raise ValueError(f"事实 {fid} 缺少物理绑定。")
            fb = self.binding.facts[fid]
            if fact.day_term not in self.glossary.terms:
                raise ValueError(f"事实 {fid} 的 day_term 未在词汇表登记。")
            if not set(fact.grain_terms) <= set(self.glossary.terms):
                raise ValueError(f"事实 {fid} 的 grain_terms 未在词汇表登记。")
            if fact.day_term not in fb.term_columns or not set(fact.grain_terms) <= set(fb.term_columns):
                raise ValueError(f"事实 {fid} 的 day_term 与 grain_terms 必须直接绑定在事实表 term_columns 上，不得由关系边代供。")
            dup_fact_rel = sorted(set(fb.term_columns) & relation_terms_by_fact[fid])
            if dup_fact_rel:
                raise ValueError(f"事实 {fid} 的物理绑定与关系边重复提供同一逻辑字段：{dup_fact_rel}。")
            for rel in self.binding.relations.values():
                if rel.from_fact == fid and rel.temporal_anchor == "as_of_date" and not fb.known_at_column:
                    raise ValueError(f"事实 {fid} 使用 as_of_date 锚点时态关系 {rel.edge_id} 时必须声明事实表 known_at_column。")
            if fact.revision_mode in ("latest", "increments") and not fb.revision_column:
                raise ValueError(f"事实 {fid} 的修订模式 {fact.revision_mode} 必须声明 revision_column。")
            if fact.revision_mode == "effective_view" and not fb.effective_view_proof:
                raise ValueError(f"事实 {fid} 的 effective_view 模式必须提供 effective_view_proof。")

            needed_terms: set[str] = {fact.day_term, *fact.grain_terms}
            if fact.population:
                needed_terms.update(fact.population.referenced_terms())
            if self.evaluation_scope.population:
                needed_terms.update(self.evaluation_scope.population.referenced_terms())
            for op in self.operands.values():
                if op.fact_id == fid:
                    if op.measure_term:
                        needed_terms.add(op.measure_term)
                    if op.where:
                        needed_terms.update(op.where.referenced_terms())
            for layer in self.rule_layers:
                if layer.target_scope == "population" or (
                    layer.target_scope in self.operands and self.operands[layer.target_scope].fact_id == fid
                ):
                    needed_terms.update(layer.predicate.referenced_terms())
                    if layer.applies_to is not None:
                        needed_terms.update(layer.applies_to.referenced_terms())
            bound_terms = set(fb.term_columns.keys()) | relation_terms_by_fact[fid]
            missing_terms = sorted(needed_terms - bound_terms)
            if missing_terms:
                raise ValueError(f"事实 {fid} 的物理绑定缺少逻辑字段映射：{missing_terms}。")

            if self.numeric.mode == "strict_exact":
                for col, sql_type in fb.physical_types.items():
                    if _BINARY_FLOAT_RE.search(sql_type):
                        raise ValueError(
                            f"strict_exact 模式禁止绑定二进制浮点列 {col}（{sql_type}）；"
                            "请切换为 bounded_decimal 并声明 decimal_scale。"
                        )

        # 5. Validate per-fact assurance coverage (mandatory for `published`, optional for `draft_explore`)
        for ctrl in self.assurance.batch_controls:
            if ctrl.fact_id not in self.facts:
                raise ValueError(f"L2 批次控制引用了未知事实 {ctrl.fact_id}。")

        rosters = self.assurance.effective_rosters()
        l3_covered: set[str] = set()
        for r in rosters:
            if r.fact_id not in self.facts:
                raise ValueError(f"L3 独立应报清单引用了未知事实 {r.fact_id}。")
            fact = self.facts[r.fact_id]
            if len(r.key_columns) != len(fact.grain_terms):
                raise ValueError(
                    f"事实 {r.fact_id} 的清单键数（{len(r.key_columns)}）与事实粒度键数（{len(fact.grain_terms)}）不兼容。"
                )
            fb = self.binding.facts[r.fact_id]
            if r.source_id == fb.source_id:
                raise ValueError(f"事实 {r.fact_id} 的 L3 应报清单必须使用独立于事实表的 source_id。")
            if fb.snapshot_id and r.snapshot_id == fb.snapshot_id:
                raise ValueError(f"事实 {r.fact_id} 的 L3 应报清单必须使用独立于事实表的 snapshot_id。")
            if self.lifecycle == "published" and not r.independent_attested:
                raise ValueError(f"已发布指标的事实 {r.fact_id} 清单必须具备 independent_attested=True。")
            l3_covered.add(r.fact_id)

        if self.lifecycle == "published":
            if self.assurance.minimum_publish_level == "L3":
                missing_l3 = sorted(set(self.facts) - l3_covered)
                if missing_l3:
                    raise ValueError(f"已发布 L3 指标缺少事实级独立应报清单覆盖：{missing_l3}。")
            else:
                l2_covered = {ctrl.fact_id for ctrl in self.assurance.batch_controls}
                uncovered = sorted(set(self.facts) - l3_covered - l2_covered)
                if uncovered:
                    raise ValueError(f"已发布 L2 指标缺少未覆盖事实的批次控制依据：{uncovered}。")
        return self


class ReleaseWrapperV2(Contract):
    """Immutable release envelope preserving legacy replay mappings alongside DefinitionGraph."""

    release_id: Member
    space_id: str = Field(min_length=1, max_length=96)
    version: StrictInt = Field(ge=1)
    definition: DefinitionGraph
    fingerprint: str = Field(min_length=16, max_length=128)
    legacy_format: Literal["tallygraph/1", "tallygraph/scoped-2"] | None = None
    legacy_fingerprint: str | None = None
    legacy_manifest: Json | None = None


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

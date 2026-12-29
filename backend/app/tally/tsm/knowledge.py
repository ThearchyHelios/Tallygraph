"""Bounded, typed, declarative input to the semantic compiler. No source SQL."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, NamedTuple, Self

from pydantic import (
    ConfigDict, Field, StrictBool, StrictInt, StringConstraints, ValidationInfo, field_validator, model_validator,
)

from ..contracts import Contract, Key, Label, Member, Refusal, digest, exact, number
from ..v2_contracts import (
    DefinitionGraph, FormulaNode, JoinKeyPair, MetricRef, RelationProbeSpec, RosterBinding, RuleLayer,
    SemanticProjectionDigest, TableTag,
)
from ..v2_contracts.phase3_planning import _MAX_METRIC_RELEASES, _combine_unit_maps, _unit_map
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
    fact_id: Key | None = Field(default=None, exclude_if=lambda v: v is None)
    unit: str | None = Field(default=None, max_length=40, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def typed(self) -> Self:
        if bool(self.field) != (self.op == "sum"):
            raise ValueError("求和必须指定一个数值字段，计数按事实身份，不指定字段。")
        fields(self.where)
        return self


MetricTag = Annotated[str, StringConstraints(pattern=r"^M([1-9]|[12][0-9]|3[0-2])$", strip_whitespace=False)]
UnitMap = dict[Annotated[str, Field(min_length=1, max_length=40)], StrictInt]


class _Unit(NamedTuple):
    label: str
    dimensions: UnitMap


def _checked_unit(declared: str, label: str = "", dimensions: UnitMap | None = None) -> _Unit:
    """A label can supply a missing unit, but cannot change an inferred base dimension."""
    if declared and label and label != declared:
        raise ValueError("声明单位与推导结果不一致。")
    if declared and dimensions and len(dimensions) == 1 and 1 in dimensions.values() and declared not in dimensions:
        raise ValueError("声明单位与推导量纲不一致。")
    return _Unit(declared or label, dimensions or _unit_map(declared or label))


class _MetricPin(MetricRef):
    """Host-only dimensions and transitive object revisions. An empty map means proven dimensionless."""
    model_config = ConfigDict(frozen=True)
    unit: str = Field(max_length=40)
    unit_map: UnitMap | None = Field(default=None, exclude_if=lambda v: v is None)
    dependencies: dict[Key, Member] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES - 1,
                                            exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def resolved(self) -> Self:
        if self.unit_map is None and not self.unit:
            raise ValueError("无单位标签的发布指标必须提供已核验的量纲。")
        if self.unit_map is not None and (0 in self.unit_map.values() or self.unit and not self.unit_map):
            raise ValueError("发布指标量纲无效。")
        _checked_unit(self.unit, dimensions=self.unit_map)
        if self.object_id in self.dependencies or self.release_id in self.dependencies.values():
            raise ValueError("发布指标不得依赖自身。")
        return self


def _revisions(refs):
    """Each candidate is one DAG. Shared children are legal, sibling revisions are not."""
    objects = {}
    for ref in refs:
        for oid, rid in [(ref.object_id, ref.release_id), *ref.dependencies.items()]:
            if objects.setdefault(oid, rid) != rid:
                raise ValueError("同一候选不得同时使用一个业务对象的多个修订。")
    if len(objects) > _MAX_METRIC_RELEASES or len(set(objects.values())) != len(objects):
        raise ValueError("发布版本身份不一致或依赖数量超过上限。")
    return objects


def _formula_unit(node: FormulaNode, units: dict[str, _Unit], ref: _MetricPin | None) -> _Unit:
    """Use the same bottom-up dimensional rules for published graphs and proposed variants."""
    if node.op == "metric_ref":
        if ref is None:
            raise ValueError("未解析引用指标的量纲。")
        return _checked_unit(node.unit, ref.unit, ref.unit_map)
    if node.op == "constant":
        return _checked_unit(node.unit)
    children = [units[i].dimensions for i in node.inputs]
    label = ""
    if node.op in ("add", "subtract"):
        labels = {units[i].label for i in node.inputs if units[i].label}
        if any(c != children[0] for c in children[1:]) or len(labels) > 1:
            raise ValueError("组合公式不能直接加减不同单位。")
        label = next(iter(labels), "")
    return _checked_unit(node.unit, label, _combine_unit_maps(node.op, children))


class MetricRefProposal(_MetricPin):
    """Only the host writes pins. A provider sees the study-local tag."""

    metric_tag: MetricTag


class PublishedMetric(_MetricPin):
    name: Label
    assurance_level: Literal["L2", "L3"]
    lifecycle: Literal["published"] = "published"

    @classmethod
    def from_graph(cls, graph: DefinitionGraph, children: dict[str, PublishedMetric], **pin) -> Self:
        units = {}
        if not graph.scalar_only:
            for key in graph.topological_order():
                if key in graph.operands:
                    op = graph.operands[key]
                    source = (graph.glossary.terms[op.measure_term].unit
                              if op.measure_term and op.op not in ("count", "distinct") else "")
                    units[key] = _checked_unit(op.unit, source)
                else:
                    node = graph.formulas[key]
                    child = children.get(node.metric_ref.release_id) if node.metric_ref else None
                    units[key] = _formula_unit(node, units, child)
        label, dimensions = (_checked_unit(graph.unit) if graph.scalar_only
                             else _checked_unit(graph.unit, *units[graph.output]))
        # Preserve the existing wire when the label alone carries the complete map.
        return cls(**pin, object_id=graph.object_id, name=graph.name, lifecycle=graph.lifecycle,
                   assurance_level=graph.assurance.minimum_publish_level, unit=label,
                   unit_map=None if label and dimensions == _unit_map(label) else dimensions,
                   dependencies=_revisions(children.values()))

    def pin(self, tag: str) -> MetricRefProposal:
        return MetricRefProposal(metric_tag=tag, **self.model_dump(include=set(_MetricPin.model_fields)))


def metric_catalog(snapshot, *, object_id=None, previous=None) -> dict[str, MetricRefProposal]:
    """Validate a host snapshot, including its tag namespace, before binding either extraction."""
    if (not isinstance(snapshot, dict) or len(snapshot) > 32
            or set(snapshot) != {f"M{i + 1}" for i in range(len(snapshot))}):
        raise ValueError("发布指标目录编号无效。")
    refs = {tag: PublishedMetric.model_validate(entry).pin(tag) for tag, entry in snapshot.items()}
    if (len({ref.release_id for ref in refs.values()}) != len(refs)
            or any(ref.object_id == object_id or ref.release_id == previous or object_id in ref.dependencies
                   or previous in ref.dependencies.values() for ref in refs.values())):
        raise ValueError("发布指标不可重复或指向自身。")
    return refs


def composite(proposal: dict | None) -> bool:
    return any(v.get("formulas") for v in (proposal or {}).get("variants", ()))


class FormulaProposal(FormulaNode):
    """Share the IR's arity, numeric and denominator rules. Never deserialize model-supplied pins."""

    label: Label = "计算项"
    metric_ref: MetricRefProposal | None = None

    @field_validator("metric_ref", mode="before")
    @classmethod
    def bind(cls, value, info: ValidationInfo):
        if value is None or info.context is None:
            return value  # Already pinned storage wire.
        if not isinstance(value, str) or value not in info.context.get("metric_refs", {}):
            raise ValueError("metric_ref 只能填写获准目录中的 M 编号。")
        return info.context["metric_refs"][value]


def _formula_projection(nodes, output, operands, unit):
    """Validate the reachable DAG and identify each subexpression independently of model labels and IDs."""
    graph = {node.node_id: node for node in nodes}
    if (len(graph) != len(nodes) or graph.keys() & {"left", "right"} or output not in graph
            or not any(node.metric_ref for node in nodes)):
        raise ValueError("组合公式须指定唯一节点、已发布指标和有效输出。")
    hashes = {name: name for name in operands}
    units = {name: _checked_unit(term.unit or "") for name, term in operands.items()}
    depths = dict.fromkeys(operands, 0)
    used = {output}
    canonical = {}
    try:
        order = tuple(TopologicalSorter({k: n.inputs for k, n in graph.items()}).static_order())
    except CycleError:
        raise ValueError("组合公式不得循环引用。") from None
    for key in order:
        if key in operands:
            continue
        if key not in graph:
            raise ValueError("组合公式引用未知节点。")
        node = graph[key]
        used.update(node.inputs)
        depths[key] = 1 + max((depths[i] for i in node.inputs), default=0)
        if depths[key] > 16:
            raise ValueError("组合公式超过 16 层。")
        units[key] = _formula_unit(node, units, node.metric_ref)
        part = {"op": node.op, "unit": units[key].label}
        if node.metric_ref:
            # Tag assignment is catalog presentation. The immutable pin is semantic.
            part["metric_ref"] = node.metric_ref.model_dump(mode="json", exclude={"metric_tag"})
        elif node.op == "constant":
            try:
                part["constant_value"] = exact(number(node.constant_value))
            except Refusal as exc:
                raise ValueError(exc.message) from None
        else:
            args = [hashes[i] for i in node.inputs]
            part["inputs"] = sorted(args) if node.op in ("multiply", "add") else args
            if node.op == "divide":
                part["denominator"] = node.denominator
                divisor = graph.get(node.inputs[1])
                if divisor and divisor.op == "constant":
                    value = number(divisor.constant_value)
                    if not value or (node.denominator == "positive" and value < 0):
                        raise ValueError("分母常量不符合指定的取值范围。")
        hashes[key] = digest(part)
        canonical[hashes[key]] = part
    if used != graph.keys() | operands.keys():
        raise ValueError("组合公式不能包含未参与输出的计算项。")
    _checked_unit(unit, *units[output])
    return dict(formulas=[canonical[k] for k in sorted(canonical)], output=hashes[output])


class RelationCandidate(Contract):
    """Study-local references only. The host resolves the dimension's source and pin."""

    role: Key
    dimension_table: TableTag
    join_keys: list[JoinKeyPair] = Field(min_length=1, max_length=8)
    edge_id: Key | None = None
    from_fact: Key | None = None
    allow_self_join: StrictBool = False
    cardinality: Literal["1:1", "N:1"] = "N:1"
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = "fact_day"
    unmatched_policy: Literal["allow_null", "reject", "unknown_member"] = "allow_null"
    valid_from_col: Column | None = None
    valid_to_col: Column | None = None
    known_at_col: Column | None = None
    revision_col: Column | None = None
    cancelled_col: Column | None = None
    exposed_field: Column | None = None
    exposed_terms: dict[Key, Column] = Field(default_factory=dict, max_length=64)

    def terms(self):
        return self.exposed_terms or ({self.role: self.exposed_field} if self.exposed_field else {})

    def probe(self, fact: Fact, **window) -> RelationProbeSpec:
        exposed = self.exposed_field or min(self.exposed_terms.values(), default=None)
        mode = fact.revision_mode or "unique"
        # rows/effective_view need evidence this diagnostic cannot express.
        # Carry the grain but leave mode absent, which forces raw_only.
        supported = mode in ("unique", "latest", "increments")
        return RelationProbeSpec(
            table=fact.table, dimension_table=self.dimension_table, role=self.role, join_keys=self.join_keys,
            allow_self_join=self.allow_self_join, exposed_field=exposed,
            temporal_mode=self.temporal_mode, temporal_anchor=self.temporal_anchor, fact_day_col=fact.day,
            valid_from_col=self.valid_from_col, valid_to_col=self.valid_to_col, known_at_col=self.known_at_col,
            dim_revision_col=self.revision_col, dim_cancelled_col=self.cancelled_col,
            fact_key_cols=fact.keys, fact_known_at_col=fact.known_at_col, fact_cancelled_col=fact.cancelled_col,
            fact_revision_mode=mode if supported else None, fact_revision_col=fact.revision_col if supported else None,
            **window,
        )

    @model_validator(mode="after")
    def temporal(self) -> Self:
        if self.exposed_field and self.exposed_terms and self.exposed_field not in self.exposed_terms.values():
            raise ValueError("探查列必须对应暴露的角色字段。")
        if self.temporal_mode != "static" and not self.terms():
            raise ValueError("时态关系须声明维度的角色字段。")
        controls = [c for c in (self.valid_from_col, self.valid_to_col, self.known_at_col,
                                self.revision_col, self.cancelled_col) if c]
        if len(controls) != len(set(controls)):
            raise ValueError("时态控制列不可重复。")
        return self


class Interpretation(Contract):
    meaning: Label
    quote: Label
    population: Expression = Field(default_factory=list)
    left: Input | None
    right: Input | None = None
    relations: list[RelationCandidate] = Field(default_factory=list, max_length=32, exclude_if=lambda v: not v)
    rule_layers: list[RuleLayer] = Field(default_factory=list, max_length=64, exclude_if=lambda v: not v)
    formulas: list[FormulaProposal] = Field(default_factory=list, max_length=64, exclude_if=lambda v: not v)
    output: Key | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="before")
    @classmethod
    def no_local_input(cls, data):
        if isinstance(data, dict) and data.get("formulas") and "left" not in data:
            return dict(data, left=None)
        return data

    @model_validator(mode="after")
    def computation(self) -> Self:
        if bool(self.formulas) != bool(self.output):
            raise ValueError("组合公式须同时指定 formulas 和 output。")
        if self.formulas:
            _revisions(node.metric_ref for node in self.formulas if node.metric_ref)
        if not self.formulas and (not self.left or any(part.unit is not None for part in self.inputs().values())):
            raise ValueError("未声明组合公式时须提供 left，计算项不另设单位。")
        return self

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


Variant = Interpretation


class Fact(Relation):
    """Absent lifecycle fields preserve the exact Phase 1 proposal wire."""

    fact_id: Key | None = Field(default=None, exclude_if=lambda v: v is None)
    revision_mode: Literal["rows", "unique", "latest", "increments", "effective_view"] | None = Field(
        default=None, exclude_if=lambda v: v is None)
    revision_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    cancelled_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    known_at_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    moved_day_policy: Literal["day_scoped", "reject_moved_day"] | None = Field(
        default=None, exclude_if=lambda v: v is None)
    missing_group: Literal["unknown", "structural_zero"] | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="before")
    @classmethod
    def original_link(cls, value):
        return value.wire() if type(value) is Relation else value

    @model_validator(mode="after")
    def lifecycle(self) -> Self:
        if self.revision_mode in ("latest", "increments") and not self.revision_col:
            raise ValueError("修订或增量模式须指定修订列。")
        controls = [c for c in (self.revision_col, self.cancelled_col, self.known_at_col) if c]
        if len(set(controls)) != len(controls):
            raise ValueError("修订、撤销与知识时点须使用不同列。")
        return self


class Proposal(Contract):
    name: Label
    unit: str = Field(max_length=40)
    fact: Fact | None
    roster: Relation | None = None
    axes: dict[Column, Label]
    types: dict[Column, predicates.Kind] = Field(default_factory=dict)
    variants: list[Interpretation] = Field(min_length=1, max_length=5)
    question: str = Field(default="", max_length=700)
    unresolved: list[Label] = Field(default_factory=list, max_length=12)
    extra_facts: list[Fact] = Field(default_factory=list, max_length=23, exclude_if=lambda v: not v)
    relations: list[RelationCandidate] = Field(default_factory=list, max_length=32, exclude_if=lambda v: not v)
    rule_layers: list[RuleLayer] = Field(default_factory=list, max_length=64, exclude_if=lambda v: not v)

    @model_validator(mode="before")
    @classmethod
    def no_local_fact(cls, data):
        if (isinstance(data, dict) and "fact" not in data and isinstance(data.get("variants"), list)
                and all(isinstance(v, dict) and v.get("formulas") for v in data["variants"])):
            return dict(data, fact=None)
        return data

    def metric_refs(self) -> dict[str, MetricRefProposal]:
        refs = {}
        for variant in self.variants:
            for node in variant.formulas:
                ref = node.metric_ref
                if ref and refs.setdefault(ref.metric_tag, ref) != ref:
                    raise ValueError("同一编号必须对应同一发布版本。")
        if len(refs) > 32 or len({ref.release_id for ref in refs.values()}) != len(refs):
            raise ValueError("发布指标重复或超出上限。")
        return refs

    def facts(self) -> dict[str, Fact]:
        if not self.fact:
            return {}
        return {self.fact.fact_id or "base": self.fact,
                **{f.fact_id or f.table: f for f in self.extra_facts}}

    def extended(self) -> bool:
        return bool(self.metric_refs() or self.relations or self.rule_layers or self.extra_facts
                    or self.fact.wire().keys() - Relation.model_fields.keys()
                    or any(v.relations or v.rule_layers or any(t.fact_id for t in v.inputs().values())
                           for v in self.variants))

    def _check_layers(self, variant: Interpretation):
        # Each alternative inherits the common layers, never a sibling's.
        layers = self.rule_layers + variant.rule_layers
        by_id = {r.layer_id: r for r in layers}
        if len(layers) > 64 or len(by_id) != len(layers):
            raise ValueError("规则层标识不得重复，最多 64 层。")
        if not layers:
            return
        scopes = {"population", *variant.inputs()}
        for layer in layers:
            if layer.target_scope not in scopes:
                raise ValueError("规则层 target_scope 须为 population 或本候选已声明的计算项。")
            for parent in layer.overrides:
                if parent not in by_id:
                    raise ValueError("规则层 overrides 必须指向本候选已有的规则层。")
                if by_id[parent].target_scope != layer.target_scope:
                    raise ValueError("规则层 overrides 不得跨作用域。")
        try:
            TopologicalSorter({r.layer_id: r.overrides for r in layers}).prepare()
        except CycleError:
            raise ValueError("规则层 overrides 不得形成循环。") from None

    @model_validator(mode="after")
    def typed(self) -> Self:
        if not self.fact and (self.extra_facts or self.roster or self.axes or self.types
                              or self.relations or self.rule_layers):
            raise ValueError("纯组合指标不能声明本地事实、维度或规则。")
        self.metric_refs()
        if len(set(self.axes.values())) != len(self.axes) or len(self.axes) > 24:
            raise ValueError("业务角色请使用可区分的名称，最多 24 个。")
        if self.roster and (any(self.roster.table == f.table for f in (self.fact, *self.extra_facts))
                            or len(self.roster.keys) != len(self.fact.keys)):
            raise ValueError("应报依据须独立于明细，业务键须逐一对应。")
        facts = self.facts()
        if len(facts) != int(self.fact is not None) + len(self.extra_facts):
            raise ValueError("事实标识不得重复。")
        for relation in (self.fact, self.roster, *self.extra_facts):
            if relation and relation.day in relation.keys:
                raise ValueError("业务日期会自动加入身份，keys 只写日期之外的唯一键。")
            if relation and len(set(relation.keys)) != len(relation.keys):
                raise ValueError("业务键不能重复。")
        seen = set()
        for v in self.variants:
            if v.formulas:
                if not self.fact and (v.inputs() or v.population or v.relations or v.rule_layers):
                    raise ValueError("纯组合指标不能引用本地列或条件。")
                if self.fact and (not v.left or {p.fact_id or self.fact.fact_id or "base"
                                                for p in v.inputs().values()} != facts.keys()):
                    raise ValueError("混合指标须使用已声明的每个本地事实。")
            elif not self.fact:
                raise ValueError("没有本地事实时须提供组合公式。")
            v.columns()
            if any(part.fact_id and part.fact_id not in facts for part in v.inputs().values()):
                raise ValueError("计算项引用了未知事实。")
            edges = self.relations + v.relations
            if len(edges) > 32 or len({e.edge_id or e.role for e in edges}) != len(edges):
                raise ValueError("关系边标识不得重复，最多 32 条。")
            self._check_layers(v)
            roles, exposed = set(), set()
            for edge in edges:
                parent = facts.get(edge.from_fact) if edge.from_fact else self.fact
                if not parent or edge.temporal_anchor == "as_of_date" and not parent.known_at_col:
                    raise ValueError("须绑定实际事实，as_of_date 还须提供事实知识时点列。")
                edge.probe(parent)
                fid = edge.from_fact or self.fact.fact_id or "base"
                terms = {(fid, term) for term in edge.terms()}
                if (fid, edge.role) in roles or terms & exposed:
                    raise ValueError("同一事实的关联角色与暴露词条须互相区分。")
                roles.add((fid, edge.role))
                exposed.update(terms)
            key = digest(semantic_variant(v, unit=self.unit) if v.relations or v.rule_layers or v.formulas
                         else v.model_dump(mode="json", exclude={"quote", "meaning"}))
            if key in seen:
                raise ValueError("候选计算内容相同。明确区分条件或保留一项。")
            seen.add(key)
        if len(seen) > 1 and not self.question:
            raise ValueError("有不同计算解释，须询问能区分其后果的问题。")
        return self


def _branches(expr):
    """Canonical AND/OR and membership order, preserving multiplicity and literal types."""
    def atom(test):
        if test["op"] in ("in", "not_in"):
            return {**test, "values": sorted(test["values"], key=digest)}
        return test

    return sorted((sorted(map(atom, branch), key=digest) for branch in expr), key=digest)


def _layers(layers):
    def predicate(expr):
        if expr["op"] == "leaf":
            leaf = expr["leaf"]
            if leaf["op"] in ("in", "not_in"):
                leaf = {**leaf, "values": sorted(leaf["values"], key=digest)}
            return {**expr, "leaf": leaf}
        return {**expr, "children": sorted(map(predicate, expr["children"]), key=digest)}

    def layer(value):
        # Priority is documentary only. Window, effect, scope and provenance remain bound.
        result = {k: v for k, v in value.items() if k != "priority"}
        result["overrides"] = sorted(result["overrides"])
        for key in ("predicate", "applies_to"):
            if value.get(key):
                result[key] = predicate(value[key])
        return result

    return sorted(map(layer, layers), key=lambda x: x["layer_id"])


def _relations(edges):
    return sorted(({**e, "join_keys": sorted(e["join_keys"], key=digest)} for e in edges), key=digest)


def semantic_variant(variant: dict | Interpretation, *, unit="") -> dict:
    """A comparable candidate without model prose or citation positions."""
    parsed = variant if isinstance(variant, Interpretation) else None
    if parsed:
        variant = parsed.wire()
    result = {"population": _branches(variant["population"])}
    for slot in ("left", "right"):
        term = variant[slot]
        result[slot] = {**term, "where": _branches(term["where"])} if term else None
    if variant.get("relations"):
        result["relations"] = _relations(variant["relations"])
    if variant.get("rule_layers"):
        result["rule_layers"] = _layers(variant["rule_layers"])
    if variant.get("formulas"):
        v = parsed or Interpretation.model_validate(variant)
        result.update(_formula_projection(v.formulas, v.output, v.inputs(), unit))
    return result


def semantic_projection(proposal: Proposal | dict, *,
                        fact_controls: dict[str, dict] | None = None) -> SemanticProjectionDigest:
    """Hash validated semantics without mutating the proposal or depending on JSON map order.

    Keep ordered grain columns and operand positions. Sort complete alternatives together
    with their own edges and layers so swapping rules between alternatives is observable.
    The caller supplies the exact set of fact controls in scope for the operation.
    """
    raw = Proposal.model_validate(proposal.wire() if isinstance(proposal, Proposal) else proposal).wire()
    variants = sorted(map(semantic_variant, raw["variants"]), key=digest)
    controls = {key: value.wire() if isinstance(value, RosterBinding) else value
                for key, value in (fact_controls or {}).items()}
    core = {k: raw[k] for k in ("name", "unit", "axes", "types", "fact", "roster")}
    core.update(variants=variants, extra_facts=sorted(raw.get("extra_facts", []), key=digest),
                relations=_relations(raw.get("relations", [])), rule_layers=_layers(raw.get("rule_layers", [])))
    parts = dict(
        proposal_digest=digest(core),
        facts_digest=digest([core["fact"], core["extra_facts"], core["roster"]]),
        relations_digest=digest([core["relations"],
                                 sorted((v["relations"] for v in variants if "relations" in v), key=digest)]),
        rule_layers_digest=digest([core["rule_layers"],
                                   sorted((v["rule_layers"] for v in variants if "rule_layers" in v), key=digest)]),
        controls_digest=digest(controls),
    )
    return SemanticProjectionDigest(**parts, combined_digest=digest(parts))

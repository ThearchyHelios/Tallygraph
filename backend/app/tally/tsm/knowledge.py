"""Bounded, typed, declarative input to the semantic compiler. No source SQL."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator

from ..contracts import Contract, Key, Label, Member, digest
from ..v2_contracts import (
    JoinKeyPair, RelationProbeSpec, RosterBinding, RuleLayer, SemanticProjectionDigest, TableTag,
)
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

    @model_validator(mode="after")
    def typed(self) -> Self:
        if bool(self.field) != (self.op == "sum"):
            raise ValueError("求和必须指定一个数值字段，计数按事实身份，不指定字段。")
        fields(self.where)
        return self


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
    left: Input
    right: Input | None = None
    relations: list[RelationCandidate] = Field(default_factory=list, max_length=32, exclude_if=lambda v: not v)
    rule_layers: list[RuleLayer] = Field(default_factory=list, max_length=64, exclude_if=lambda v: not v)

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
    fact: Fact
    roster: Relation | None = None
    axes: dict[Column, Label]
    types: dict[Column, predicates.Kind] = Field(default_factory=dict)
    variants: list[Interpretation] = Field(min_length=1, max_length=5)
    question: str = Field(default="", max_length=700)
    unresolved: list[Label] = Field(default_factory=list, max_length=12)
    extra_facts: list[Fact] = Field(default_factory=list, max_length=23, exclude_if=lambda v: not v)
    relations: list[RelationCandidate] = Field(default_factory=list, max_length=32, exclude_if=lambda v: not v)
    rule_layers: list[RuleLayer] = Field(default_factory=list, max_length=64, exclude_if=lambda v: not v)

    def facts(self) -> dict[str, Fact]:
        return {self.fact.fact_id or "base": self.fact,
                **{f.fact_id or f.table: f for f in self.extra_facts}}

    def extended(self) -> bool:
        return bool(self.relations or self.rule_layers or self.extra_facts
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
        if len(set(self.axes.values())) != len(self.axes) or len(self.axes) > 24:
            raise ValueError("业务角色请使用可区分的名称，最多 24 个。")
        if self.roster and (any(self.roster.table == f.table for f in (self.fact, *self.extra_facts))
                            or len(self.roster.keys) != len(self.fact.keys)):
            raise ValueError("应报依据须独立于明细，业务键须逐一对应。")
        facts = self.facts()
        if len(facts) != 1 + len(self.extra_facts):
            raise ValueError("事实标识不得重复。")
        for relation in (self.fact, self.roster, *self.extra_facts):
            if relation and relation.day in relation.keys:
                raise ValueError("业务日期会自动加入身份，keys 只写日期之外的唯一键。")
            if relation and len(set(relation.keys)) != len(relation.keys):
                raise ValueError("业务键不能重复。")
        seen = set()
        for v in self.variants:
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
            key = digest(semantic_variant(v.wire()) if v.relations or v.rule_layers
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


def semantic_variant(variant: dict) -> dict:
    """A comparable candidate without model prose or citation positions."""
    result = {"population": _branches(variant["population"])}
    for slot in ("left", "right"):
        term = variant[slot]
        result[slot] = {**term, "where": _branches(term["where"])} if term else None
    if variant.get("relations"):
        result["relations"] = _relations(variant["relations"])
    if variant.get("rule_layers"):
        result["rule_layers"] = _layers(variant["rule_layers"])
    return result


def semantic_projection(proposal: Proposal | dict, *,
                        fact_controls: dict[str, dict] | None = None) -> SemanticProjectionDigest:
    """Hash validated semantics without mutating the proposal or depending on JSON map order.

    Keep ordered grain columns and operand positions. Sort complete alternatives together
    with their own edges and layers so swapping rules between alternatives is observable.
    The caller supplies the exact set of fact controls in scope for the operation.
    """
    raw = Proposal.model_validate(proposal).wire()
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

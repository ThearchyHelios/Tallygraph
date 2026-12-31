"""Compile approved authoring inputs directly to the frozen, single execution graph.

A proposal supplies expressions and a physical field inventory. Logical identities
and public wording come from the caller's approved glossary, never model prose.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal

from ..contracts import Json, Purpose, digest, exact, require
from ..v2_contracts.phase3_planning import MetricDagBundle
from ..v2_contracts.tsm_ir import (
    AnalysisPolicyV2, AssurancePolicy, BusinessGlossary, DefinitionGraph, EntityRelation,
    EvaluationScope, FactBindingV2, FactSpec, FormulaNode, GlossaryTerm, NumericPolicy,
    OperandSpec, PhysicalBindingV2, PredicateExpr, PredicateLeaf, RuleLayer,
)
from .binding import Calendar
from .evaluation import checked_unit
from .graph import type_rule
from .knowledge import Expression, Proposal
from .predicates import Domain, literals


def compile_authoring(authoring: DefinitionGraph | Json, *, bundle: MetricDagBundle | None = None) -> DefinitionGraph:
    """Re-validate the whole wire document, even after mutable draft edits or model_copy."""
    wire = authoring.wire() if isinstance(authoring, DefinitionGraph) else authoring
    graph = DefinitionGraph.model_validate(wire)
    require(not graph.provenance.get("replay_only") or graph.lifecycle == "draft_explore",
            "legacy_replay", "历史回放口径须重新建模后才能发布。")
    checked_unit(graph, bundle=bundle)
    return graph


def _connect(op: str, nodes: list[PredicateExpr]) -> PredicateExpr | None:
    if len(nodes) < 2:
        return nodes[0] if nodes else None
    return PredicateExpr(op=op, children=nodes)


def compile_expression(branches: Expression, term_ids: Mapping[str, str],
                       domains: Mapping[str, Domain]) -> PredicateExpr | None:
    """Lift each occurrence in the old OR-of-ANDs, including typed, untrimmed literals."""
    def atom(test):
        domain = domains[test.field]
        values = literals(test, domain)
        if domain.kind == "number":
            values = [exact(v) for v in values]
        elif domain.kind == "date":
            values = [v.isoformat() for v in values]
        return PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id=term_ids[test.field], op=test.op, values=values))

    return _connect("any", [_connect("all", [atom(t) for t in branch]) for branch in branches])


def compile_proposal(
    proposal: Proposal | Json, index: int = 0, *, object_id: str, owner: str, tables: Json,
    glossary: BusinessGlossary | None = None, term_ids: Mapping[str, str] | None = None,
    space_id: str = "workspace", calendar: Calendar | None = None, binding_key: str = "default",
    readers: Sequence[str] = (), reader_groups: Sequence[str] = (), min_group_size: int | None = None,
    uses: Sequence[Purpose] = ("explore", "workflow", "investigation", "restate"),
    policy: AnalysisPolicyV2 | None = None, numeric: NumericPolicy | None = None,
    assurance: AssurancePolicy | None = None, rule_layers: Sequence[RuleLayer] = (),
    relations: Mapping[str, EntityRelation] | None = None, provenance: Json | None = None,
    lifecycle: Literal["draft_explore", "published"] = "draft_explore",
    display_format: Literal["number", "percent"] | None = None,
) -> DefinitionGraph:
    """Bind the selected variant. Publication requires independent, explicit V2 proof inputs.

    term_ids maps physical column -> approved logical ID. Without one, use
    release-local IDs and neutral labels. No column spelling becomes a label.
    """
    proposal = Proposal.model_validate(proposal)
    require(0 <= index < len(proposal.variants), "invalid_choice", "请确认候选版本。")
    rule, fact = proposal.variants[index], proposal.fact
    calendar = calendar or Calendar()
    numeric = numeric or NumericPolicy()
    glossary = glossary or BusinessGlossary()
    terms = {key: term.model_copy(deep=True) for key, term in glossary.terms.items()}
    ids = dict(term_ids or {})
    asset = tables[fact.table]
    # Approved vocabulary can supply a more specific logical interpretation
    # of physical TEXT, e.g. a reviewed code or decimal.
    types = dict(proposal.types)
    for col in rule.columns() | proposal.axes.keys():
        if term := terms.get(ids.get(col, col)):
            types.setdefault(col, term.value_kind)
    domains, _ = type_rule(proposal.model_copy(update={"types": types}), rule, tables,
                           calendar=calendar, numeric=numeric)
    measures = {part.field for part in rule.inputs().values() if part.field}
    for i, (col, domain) in enumerate(domains.items(), 1):
        if col == fact.day:
            kind, label = "date", "业务日"
        elif col in fact.keys:
            kind, label = "identity", f"业务键 {fact.keys.index(col) + 1}"
        elif col in proposal.axes:
            kind, label = "dimension", f"维度#{i}"
        elif col in measures:
            kind, label = "measure", f"字段#{i}"
        else:
            kind, label = "attribute", f"属性#{i}"
        term_id = ids.setdefault(col, col if col in terms else "t_" + digest([object_id, col])[:24])
        if term_id not in terms:
            terms[term_id] = GlossaryTerm(term_id=term_id, display_name=label, kind=kind, value_kind=domain.kind)
        require(terms[term_id].value_kind == domain.kind, "term_type", "词条与字段的已确认类型不一致。")
    columns = {ids[c]: c for c in domains}
    require(len(columns) == len(domains), "term_collision", "同一事实的不同列不能覆盖同一逻辑词条。")
    for layer in rule_layers:
        required = layer.predicate.referenced_terms()
        if layer.applies_to:
            required.update(layer.applies_to.referenced_terms())
        for key in sorted(required):
            if key in columns or any(key in edge.exposed_terms for edge in (relations or {}).values()):
                continue
            matches = [col for col, term_id in ids.items() if term_id == key and col in asset["columns"]]
            require(len(matches) == 1 and key in terms, "rule_binding", "规则层词条缺少唯一的字段绑定。")
            col = matches[0]
            columns[key] = col
    ratio = ("left", "right") if rule.right else None
    if display_format is None:
        display_format = "percent" if ratio and proposal.unit == "%" else "number"
    operands = {}
    for key, part in rule.inputs().items():
        term = terms[ids[part.field]] if part.field else None
        operands[key] = OperandSpec(
            operand_id=key, label=term.display_name if term else "计数", fact_id="base", op=part.op,
            measure_term=term.term_id if term else None, where=compile_expression(part.where, ids, domains),
            unit=(term.unit if term else "") if ratio else proposal.unit,
        )
    formulas = {"result": FormulaNode(node_id="result", label="比率", op="divide", inputs=list(ratio),
                                       unit=proposal.unit)} if ratio else {}
    comparison = "percentage_points" if display_format == "percent" else "difference"
    settings = policy.wire() if policy else {"compare": comparison}
    if min_group_size is not None:
        settings["min_group_size"] = min_group_size
    if ratio and not settings.get("ratio"):
        settings["ratio"] = ratio
    base = FactSpec(fact_id="base", label="业务事实", day_term=ids[fact.day],
                    grain_terms=[ids[c] for c in fact.keys], revision_mode="unique")
    link = FactBindingV2(fact_id="base", source_id=asset["source_id"], table=asset["table"],
                         snapshot_id=asset.get("snapshot_id"), day_column=fact.day, day_kind=fact.date_kind,
                         term_columns=columns, physical_types={col: asset["columns"][col] for col in columns.values()})
    graph = DefinitionGraph(
        lifecycle=lifecycle, object_id=object_id, owner=owner, name=proposal.name, space_id=space_id,
        unit=proposal.unit, display_format=display_format,
        glossary=BusinessGlossary(version=glossary.version, terms=terms),
        evaluation_scope=EvaluationScope(population=compile_expression(rule.population, ids, domains),
                                         calendar_zone=calendar.zone),
        facts={"base": base}, operands=operands, formulas=formulas, output="result" if ratio else "left",
        policy=AnalysisPolicyV2.model_validate(settings), numeric=numeric, assurance=assurance or AssurancePolicy(),
        rule_layers=list(rule_layers), provenance=provenance or {},
        binding=PhysicalBindingV2(key=binding_key, calendar=calendar, facts={"base": link},
                                  relations=dict(relations or {}), readers=list(readers),
                                  reader_groups=list(reader_groups), uses=list(uses)),
    )
    return compile_authoring(graph)

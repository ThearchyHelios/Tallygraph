"""Compile explicit, time-scoped rule inheritance into ordinary TSM predicates."""
from __future__ import annotations

from datetime import timedelta
from itertools import combinations, islice, pairwise

from pydantic import ValidationError

from ..contracts import Key, Period, Refusal, digest, require
from ..v2_contracts import (
    CompiledRuleSchedule, DefinitionGraph, FactSpec, PredicateExpr, PredicateLeaf,
    RuleConflictWitness, RuleLayer, RuleWindowSlice,
)
from . import logic
from .identity import layer_semantics
from .predicates import INVERSE

__all__ = ["DefaultRuleCompiler", "compile_schedule", "detect_conflicts", "verify_schedule"]


def _leaf(term, op, *values):
    return PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id=term, op=op, values=list(values)))


def _combine(op: str, expressions: list[PredicateExpr]) -> PredicateExpr:
    # Flatten like operators and share repeated clauses (e.g. equivalent siblings).
    unique = {}
    for expr in expressions:
        for part in expr.children if expr.op == op else [expr]:
            unique.setdefault(digest(part.wire()), part)
    parts = list(unique.values())
    if len(parts) == 1:
        return parts[0]
    if len(parts) > 64:
        parts = [PredicateExpr(op=op, children=parts[i:i+64]) for i in range(0, len(parts), 64)]
    return PredicateExpr(op=op, children=parts)


def _truth(expr: PredicateExpr, *, positive=True) -> PredicateExpr:
    """Total predicate for IS TRUE (or IS FALSE), distributing NOT before testing NULL."""
    if expr.op == "not":
        return _truth(expr.children[0], positive=not positive)
    if expr.op == "leaf":
        atom = expr.leaf
        test = expr if positive else _leaf(atom.term_id, INVERSE[atom.op], *atom.values)
        if atom.op in ("is_null", "present"):
            return test
        return _combine("all", [_leaf(atom.term_id, "present"), test])
    op = expr.op if positive else ("any" if expr.op == "all" else "all")
    return _combine(op, [_truth(child, positive=positive) for child in expr.children])


def _not(expr: PredicateExpr) -> PredicateExpr:
    return PredicateExpr(op="not", children=[expr])


def _any_true(guards: list[PredicateExpr]) -> PredicateExpr:
    """Coalesce equality guards on one term before adding NULL checks."""
    first = guards[0].leaf
    if len(guards) > 1 and first and all(
            g.leaf and g.leaf.term_id == first.term_id and g.leaf.op in ("eq", "in") for g in guards):
        values = list(dict.fromkeys(v for g in guards for v in g.leaf.values))
        guards = [_leaf(first.term_id, "in", *values[i:i+500]) for i in range(0, len(values), 500)]
    return _combine("any", [_truth(guard) for guard in guards])


def _window(day: Key, period: Period | None) -> PredicateExpr:
    # The contract spells >= as "ge". Even an unbounded pair needs a legal
    # business day for a counterexample, never a NULL or out-of-range date.
    start = period.start.isoformat() if period else "1900-01-01"
    end = period.end.isoformat() if period else "9998-12-31"
    return _combine("all", [_leaf(day, "ge", start), _leaf(day, "lt", end)])


def _intersects(a: Period | None, b: Period | None) -> bool:
    return a is None or b is None or (a.start < b.end and b.start < a.end)


def _overlap(*windows: Period | None) -> Period | None:
    finite = [w for w in windows if w]
    return Period(start=max(w.start for w in finite), end=min(w.end for w in finite)) if finite else None


def _layers(graph: DefinitionGraph, target_scope: Key, period: Period | None = None) -> list[RuleLayer]:
    require(target_scope == "population" or target_scope in graph.operands,
            "rule_scope", "规则作用域须为总体或已登记的操作数。")
    require(len(graph.rule_layers) <= 64, "rule_schedule_overflow", "规则计划超过 64 层。")
    if not graph.rule_layers:
        return []
    # Revalidate mutable authoring edits, in particular override cycles and
    # cross-scope edges. Do not alias an approved graph's leaves in a plan.
    try:
        layers = DefinitionGraph.model_validate(graph.wire()).rule_layers
    except ValidationError:
        raise Refusal("invalid_rule_graph", "规则、词条或覆盖关系与获准定义不一致。") from None
    return sorted((r for r in layers if r.target_scope == target_scope
                   and _intersects(r.effective, period)), key=lambda r: r.layer_id)


def _binding_aliases(graph: DefinitionGraph, fact: FactSpec) -> tuple[tuple[str, ...], ...]:
    """Each edge is a separate lookup, even for the same table and column."""
    bindings = [graph.binding.facts[fact.fact_id].term_columns]
    bindings.extend(r.exposed_terms for r in graph.binding.relations.values() if r.from_fact == fact.fact_id)
    aliases = []
    for binding in bindings:
        columns = {}
        for term, column in binding.items():
            columns.setdefault(column, []).append(term)
        aliases.extend(tuple(sorted(group)) for group in columns.values() if len(group) > 1)
    return tuple(sorted(aliases))


def _proof_domain(graph: DefinitionGraph, fact: FactSpec, layers: list[RuleLayer]) -> list:
    terms = {fact.day_term, *fact.grain_terms}
    for layer in layers:
        terms.update(layer.predicate.referenced_terms())
        if layer.applies_to:
            terms.update(layer.applies_to.referenced_terms())
    aliases = [group for group in _binding_aliases(graph, fact) if not terms.isdisjoint(group)]
    terms.update(k for group in aliases for k in group)
    domain = [fact.fact_id, fact.day_term, sorted(fact.grain_terms), graph.numeric.wire(),
              {k: graph.glossary.terms[k].value_kind for k in terms if k in graph.glossary.terms},
              [layer_semantics(r) for r in layers]]
    if aliases:
        domain.append(aliases)
    return domain


def _conflicts(graph: DefinitionGraph, fact: FactSpec, layers: list[RuleLayer], period: Period | None):
    day = fact.day_term
    require(graph.glossary.terms[day].value_kind == "date", "rule_scope", "规则业务日必须绑定日期类型。")
    aliases = _binding_aliases(graph, fact)
    grain = [_leaf(k, "present") for k in fact.grain_terms]
    for left, right in combinations(layers, 2):
        if (left.layer_id in right.overrides or right.layer_id in left.overrides
                or not _intersects(left.effective, right.effective)):
            continue
        overlap = _overlap(left.effective, right.effective, period)
        # A third layer may resolve this pair on part (or all) of the overlap.
        # An edge suppresses its named parent only on its own TRUE domain.
        blockers = [r for r in layers if (left.layer_id in r.overrides or right.layer_id in r.overrides)
                    and _intersects(r.effective, overlap)]
        required = [_window(day, overlap), *grain, left.applies_to, right.applies_to]
        overrides = [(_window(day, r.effective) if r.effective else None, r.applies_to) for r in blockers]
        relation, witness = logic.rule_relation(
            left.predicate, right.predicate, graph.glossary, numeric=graph.numeric,
            exclude_left=left.effect == "exclude", exclude_right=right.effect == "exclude",
            required=required, overrides=overrides, aliases=aliases)
        if relation == "equal":
            continue
        proved = relation != "unknown" and bool(witness)
        yield RuleConflictWitness(
            left_layer_id=left.layer_id, right_layer_id=right.layer_id, target_scope=left.target_scope,
            overlap_window=overlap, relation=relation if proved else "unknown", typed_witness=witness,
            proof_status="counterexample_proved" if proved else "mdd_unknown_fail_closed",
            witness_description=("同一适用域内，一层计入该输入，另一层排除该输入。" if proved
                                 else "无法在类型域及判定预算内证明规则互斥或等效，须明确覆盖关系。"),
            overlapping_domain_digest=digest([overlap.wire() if overlap else None,
                                              _proof_domain(graph, fact, [left, right, *blockers])]),
        )


def detect_conflicts(graph: DefinitionGraph, *, target_scope: Key = "population") -> list[RuleConflictWitness]:
    """Report each conflicting pair once, preferring a concrete path over an unknown verdict."""
    layers = _layers(graph, target_scope)
    facts = sorted(graph.facts) if target_scope == "population" else [graph.operands[target_scope].fact_id]
    results = {}
    for fid in facts:
        for conflict in _conflicts(graph, graph.facts[fid], layers, None):
            key = conflict.left_layer_id, conflict.right_layer_id
            if key not in results or results[key].relation == "unknown":
                results[key] = conflict
    return list(results.values())


def _slice(period: Period, layers: list[RuleLayer]) -> RuleWindowSlice:
    active, overridden, clauses = [], [], []
    decisions = {}
    for layer in layers:
        children = [child for child in layers if layer.layer_id in child.overrides]
        if any(child.applies_to is None for child in children):
            overridden.append(layer.layer_id)
            continue
        active.append(layer.layer_id)
        # With the same pass condition and the same overriding children,
        # (A implies P) AND (B implies P) is (A OR B) implies P.
        key = layer.effect == "exclude", digest(layer.predicate.wire()), tuple(c.layer_id for c in children)
        decisions.setdefault(key, (layer, children, []))[2].append(layer.applies_to)
    for layer, children, guards in decisions.values():
        # A layer is a constraint unless it is outside its own applicability
        # or an explicit child replaces it. Partial overrides retain both IDs.
        alternatives = [_not(_any_true(guards))] if None not in guards else []
        if children:
            alternatives.append(_any_true([child.applies_to for child in children]))
        decision = _truth(layer.predicate)
        alternatives.append(_not(decision) if layer.effect == "exclude" else decision)
        clauses.append(_combine("any", alternatives))
    return RuleWindowSlice(period=period, active_layer_ids=active, overridden_layer_ids=overridden,
                           effective_predicate=_combine("all", clauses) if clauses else None)


def _compact(day, groups, window):
    """Factor common conjuncts without replacing FALSE with UNKNOWN at NULL."""
    branches, guarded = [], {}
    # With exclusively negative decisions, collect the *rejections* and
    # complement their union once. Gaps reject nothing. Inside the period
    # exactly one date guard holds, and the decisions are already total.
    rejecting = all(expr is None or expr.op == "not" for expr, _ in groups.values())
    for key, (expr, dates) in groups.items():
        if rejecting:
            if expr is None:
                continue
            expr = expr.children[0]
        if len(dates) == 1:
            guard = _leaf(day, "eq", dates[0])
        elif len(groups) > 1 and len(dates) > window.days // 2:
            # The outer period guard makes the complement exact, even for
            # years of identity days around a few one-day rules.
            other = sorted(d for k, (_, days) in groups.items() if k != key for d in days)
            guard = _combine("all", [_leaf(day, "not_in", *other[i:i+500]) for i in range(0, len(other), 500)])
        else:
            guard = _combine("any", [_leaf(day, "in", *dates[i:i+500]) for i in range(0, len(dates), 500)])
        # (D1 AND present(x) AND P1) OR (D2 AND present(x) AND P2)
        # distributes in three-valued logic too. Never pull a test through
        # NOT (in particular an exclusion) or out of an applicability OR.
        if expr and expr.op == "all" and len(expr.children) > 1:
            first, *rest = expr.children
            if first.leaf and first.leaf.op == "present":
                guarded.setdefault(first.leaf.term_id, []).append(_combine("all", [guard, *rest]))
                continue
        branches.append(_combine("all", [guard, expr]) if expr else guard)
    for term, alternatives in guarded.items():
        branches.append(_combine("all", [_leaf(term, "present"), _combine("any", alternatives)]))
    decision = _combine("any", branches)
    return _combine("all", [_leaf(day, "present"), _window(day, window), _not(decision) if rejecting else decision])


def _lower(day: Key, slices: list[RuleWindowSlice]) -> PredicateExpr:
    # Use exact half-open guards, including identity gaps. Coalesce adjacent
    # equal decisions without erasing any provenance from the slice list.
    runs = []
    for item in slices:
        expr = item.effective_predicate
        key = digest(expr.wire() if expr else None)
        if runs and runs[-1][0] == key:
            runs[-1] = key, expr, Period(start=runs[-1][2].start, end=item.period.end)
        else:
            runs.append((key, expr, item.period))
    present = _leaf(day, "present")
    try:
        branches = [_combine("all", [_window(day, period), expr]) if expr else _window(day, period)
                    for _, expr, period in runs]
        return _combine("all", [present, _combine("any", branches)])
    except ValidationError:
        # A 129-slice schedule can exceed the frozen 128-node expression
        # bound. Factor identical decisions over their exact business dates
        # (at most 3,660), retaining the outer half-open period guard.
        groups = {}
        for key, expr, period in runs:
            _, dates = groups.setdefault(key, (expr, []))
            dates.extend((period.start + timedelta(days=i)).isoformat() for i in range(period.days))
        window = Period(start=slices[0].period.start, end=slices[-1].period.end)
        # Keep the two existing encodings first: already sealed schedules
        # must recompile to byte-identical predicates and proof digests.
        try:
            branches = []
            for expr, dates in groups.values():
                guard = _combine("any", [_leaf(day, "in", *dates[i:i+500]) for i in range(0, len(dates), 500)])
                branches.append(_combine("all", [guard, expr]) if expr else guard)
            return _combine("all", [present, _window(day, window), _combine("any", branches)])
        except ValidationError:
            return _compact(day, groups, window)


def compile_schedule(graph: DefinitionGraph, period: Period, *, fact_id: Key,
                     target_scope: Key = "population") -> CompiledRuleSchedule:
    fact = graph.facts.get(fact_id)
    require(fact and fact.day_term in graph.glossary.terms and graph.glossary.terms[fact.day_term].value_kind == "date",
            "rule_scope", "规则作用域须为具有日期类型业务日的事实。")
    layers = _layers(graph, target_scope, period)
    require(target_scope == "population" or graph.operands[target_scope].fact_id == fact_id,
            "rule_scope", "规则作用域与事实不符。")
    bounds = {period.start, period.end}
    for layer in layers:
        if layer.effective:
            bounds.update((max(period.start, layer.effective.start), min(period.end, layer.effective.end)))
    require(len(bounds) <= 130, "rule_schedule_overflow", "规则计划超过 129 个切片。")
    conflicts = list(islice(_conflicts(graph, fact, layers, period), 32))
    if conflicts:
        raise Refusal("rule_conflict", "存在尚未裁决的规则冲突。", conflicts=[c.wire() for c in conflicts])
    edges = sorted(bounds)
    slices = []
    try:
        for start, end in pairwise(edges):
            window = Period(start=start, end=end)
            slices.append(_slice(window, [r for r in layers if _intersects(r.effective, window)]))
    except ValidationError:
        raise Refusal("rule_schedule_overflow", "单一时间切片超过获准的谓词树大小或深度。") from None
    mode = "single_predicate"
    try:
        lowered = _lower(fact.day_term, slices) if layers else None
    except ValidationError:
        # Only the combination may overflow. The partition and each individual
        # effective predicate were independently validated above.
        require(len(slices) >= 2, "rule_schedule_overflow", "规则降阶后超过获准的谓词树大小或深度。")
        mode, lowered = "piecewise_slices", None
    proof = ["tsm.rules.mdd/1", target_scope, period.wire(), _proof_domain(graph, fact, layers),
             [s.wire() for s in slices], lowered.wire() if lowered else None]
    if mode == "piecewise_slices":
        proof.append(mode)
    return CompiledRuleSchedule(fact_id=fact_id, day_term=fact.day_term, target_scope=target_scope,
                                period=period.model_copy(), slices=slices, lowered_mode=mode,
                                lowered_predicate=lowered, mdd_proof_digest=digest(proof))


def verify_schedule(graph: DefinitionGraph, schedule: CompiledRuleSchedule) -> CompiledRuleSchedule:
    """Rebuild from authority. Compare wire types too (True and 1 are unequal literals)."""
    try:
        wire = schedule.wire()
        checked = CompiledRuleSchedule.model_validate(wire)
    except (AttributeError, ValidationError):
        raise Refusal("rule_schedule_mismatch", "规则计划的分区或谓词结构无效。") from None
    expected = compile_schedule(graph, checked.period, fact_id=checked.fact_id, target_scope=checked.target_scope)
    require(digest(expected.wire()) == digest(wire),
            "rule_schedule_mismatch", "规则计划与获准定义重新编译的结果不一致。")
    return expected


class DefaultRuleCompiler:
    detect_conflicts = staticmethod(detect_conflicts)
    compile_schedule = staticmethod(compile_schedule)
    verify_schedule = staticmethod(verify_schedule)

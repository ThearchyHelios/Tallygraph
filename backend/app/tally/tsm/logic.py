"""Prove relations between TSM expressions without consulting any rows.

A field changes the truth of its atoms only at their literal boundaries. Split
the *domain* there, including NULL and the complement of every enumeration.
Use one shared decision diagram for both functions. A path selects a truth
class per field, never a separate truth assignment per atom. This preserves
dependencies between occurrences, including inequalities and negations.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from functools import cache
from math import ceil, floor
from operator import ge, gt, le, lt

from ..contracts import Json, Refusal
from ..v2_contracts.tsm_ir import BusinessGlossary, NumericPolicy, PredicateExpr
from . import predicates as p
from .knowledge import Test

_ORDER = {"lt": lt, "le": le, "gt": gt, "ge": ge}
# Without schema, prove equality across all compatible interpretations.
# Identity has the same literal semantics as code. Numeric storage permits
# the extra integer literals in a boolean domain.
_TYPES = [p.domain(t, k) for t, k in (("TEXT", "text"), ("TEXT", "code"),
                                      ("INT", "number"), ("DATE", "date"), ("INT", "boolean"))]
_TERMINALS = (False, None, True)


class _Limit(Exception):
    pass


def _numeric_sample(points, rank, places):
    """Find a finite decimal in a point or open interval, on the ingest grid if bounded."""
    index = rank // 2
    for digits in range((places if places is not None else 120) + 1):
        scale = 10 ** digits
        if rank % 2:
            scaled = points[index] * scale
            if scaled.denominator != 1:
                continue
            units = int(scaled)
        elif index:
            units = floor(points[index-1] * scale) + 1
            if index < len(points) and units >= points[index] * scale:
                continue
        else:
            units = ceil(points[0] * scale) - 1 if points else 0
        return format(Decimal(f"{units}e-{digits}"), "f") if digits else units
    raise _Limit  # An abstract rational is not necessarily a legal ingest value.


def _sample(spec, points, cells, index):
    """Realize one path of the joint partition, including its explicit NULL branch."""
    if index == 0:
        return None
    rank = cells[index-1]
    if spec.kind == "number":
        return _numeric_sample(points, rank, spec.numeric.decimal_scale if spec.numeric else None)
    if spec.kind == "date":
        if rank % 2:
            return points[rank // 2].isoformat()
        return (points[rank // 2 - 1] + timedelta(days=1) if rank else date.min).isoformat()
    if rank % 2:
        return points[rank // 2]
    if spec.kind == "boolean":
        return next(v for v in (False, True) if v not in points)
    members = set(points)
    return next(x for x in (f"other_{i}" for i in range(len(points)+1)) if x not in members)


def _on_grid(points, rank, scale):
    """Singletons must be representable. Open intervals must contain a grid point."""
    i = rank // 2
    if rank % 2:
        return (points[i] * scale).denominator == 1
    return i in (0, len(points)) or floor(points[i-1] * scale) + 1 < points[i] * scale


def _partition(tests, spec, charge, samples=None):
    """Rows of an atom x cell matrix for one field, with no representative values.

    Odd ranks are singleton points, even ranks are the open intervals.
    Keeping every numeric interval is a safe superset for bounded storage.
    Unordered domains need just the points and one residual class.
    """
    literals = [p.literals(t, spec) for t in tests]
    points = sorted({v for row in literals for v in row})
    ranks = {v: 2*i+1 for i, v in enumerate(points)}
    cells = list(ranks.values())
    if spec.kind == "boolean":
        if len(points) < 2:
            cells.append(0)
    elif spec.kind == "date" and points:
        if points[0] > date.min:
            cells.append(0)
        cells.extend(2*i for i in range(1, len(points)) if (points[i]-points[i-1]).days > 1)
        if points[-1] < date.max:
            cells.append(len(points)*2)
    elif spec.kind == "number":
        cells.extend(range(0, 2*len(points)+1, 2))
    else:
        cells.append(0)
    charge(len(tests)*(len(cells)+1))
    if samples is not None:
        if spec.kind == "number" and spec.numeric and spec.numeric.mode == "bounded_decimal":
            # There is no ingest value strictly between two adjacent rounded numbers.
            scale = 10 ** spec.numeric.decimal_scale
            cells = [i for i in cells if _on_grid(points, i, scale)]
        samples.append((spec, points, cells))
    for t, row in zip(tests, literals):
        if t.op in _ORDER:
            compare, bound = _ORDER[t.op], ranks[row[0]]
            results = [compare(i, bound) for i in cells]
        elif row:
            members = {ranks[v] for v in row}
            positive = t.op in ("in", "eq")
            results = [(i in members) == positive for i in cells]
        else:
            results = [t.op == "present"] * len(cells)
        yield [p.compare(t, None, spec), *results]


def _signatures(tests, spec, charge, samples=None):
    rows = [[] for _ in tests]
    for kind in [spec] if spec else _TYPES:
        try:
            matrix = list(_partition(tests, kind, charge, samples))
        except Refusal:
            continue
        for dest, row in zip(rows, matrix):
            dest.extend(row)
    if not rows[0]:
        raise ValueError("no compatible domain")
    return rows


def _key(atom):
    return atom["field"], atom["op"], tuple((type(v), v) for v in atom.get("values", ()))


def _diagram(expressions, domains, *, omit=(), simplify=False, adjudicate=None, variables=None):
    """Ordered, reduced, multi-terminal diagram. Bounds fail closed."""
    budget = 500_000

    def charge(cost):
        nonlocal budget
        budget -= cost
        if budget < 0:
            raise _Limit

    # Node numbers 0..2 are TSM truth values. All nonterminals branch
    # on fields in the very same order on both sides.
    grouped = defaultdict(dict)
    trees = []
    for groups in expressions:
        if isinstance(groups, p.PredicateTree):
            ids = []
            for term in groups.terms:
                # Aliases share one partition of all their literals, including
                # the NULL branch. Keep the original terms for witness replay.
                field = variables.get(term.field, term.field) if variables else term.field
                key = field, term.op, tuple((type(v), v) for v in term.values)
                grouped[field][key] = term
                ids.append(key)
            trees.append((groups.logic, ids))
            continue
        if (not isinstance(groups, list) or len(groups) > 32 or any(
                not isinstance(group, list) or not 1 <= len(group) <= 32 for group in groups)):
            raise _Limit
        tree, atoms = p.expression(groups)
        ids = []
        for atom in atoms:
            if not isinstance(atom, dict) or not isinstance(atom.get("values", []), list):
                raise ValueError("expected atom dictionary")
            test = Test.model_validate(atom)
            if test.field != atom["field"] or test.op != atom["op"]:
                raise ValueError("non-canonical atom")
            key = _key(atom)
            grouped[test.field][key] = test
            ids.append(key)
        trees.append((tree, ids))
    if len(grouped) > 128:
        raise _Limit
    nodes = [(len(grouped), ())] * 3
    unique = {}

    def make(level, children):
        if all(i == children[0] for i in children):
            return children[0]
        key = level, children
        if key not in unique:
            unique[key] = len(nodes)
            nodes.append(key)
        return unique[key]

    leaves = {}
    samples = [] if adjudicate is not None else None
    names = sorted(grouped)
    for level, name in enumerate(names):
        column = grouped[name]
        rows = _signatures(list(column.values()), domains.get(name), charge, samples)
        for key, row in zip(column, rows):
            leaves[key] = make(level, tuple(_TERMINALS.index(v) for v in row))

    def branches(a, b):
        x, u = nodes[a]
        y, v = nodes[b]
        size = len(u) if x <= y else len(v)
        charge(size+1)
        return min(x, y), zip(u if x <= y else (a,)*size, v if y <= x else (b,)*size)

    @cache
    def apply(op, a, b):
        if a == b:
            return a
        if a < 3 and b < 3:
            return _TERMINALS.index(p.evaluate({op: [a, b]}, _TERMINALS.__getitem__))
        level, edges = branches(a, b)
        return make(level, tuple(apply(op, i, j) for i, j in edges))

    @cache
    def negate(node):
        if node < 3:
            return 2 - node
        level, edges = nodes[node]
        charge(len(edges))
        return make(level, tuple(negate(i) for i in edges))

    def compile_node(tree, ids):
        if tree is None:
            return 2  # unrestricted
        if type(tree) is int:
            return leaves[ids[tree]]
        if "not" in tree:
            return negate(compile_node(tree["not"], ids))
        op, children = next(iter(tree.items()))
        value = compile_node(children[0], ids)
        for child in children[1:]:
            value = apply(op, value, compile_node(child, ids))
        return value

    @cache
    def differences(a, b):
        if a == b:
            return frozenset()
        if a < 3 and b < 3:
            return frozenset([(a, b)])
        _, edges = branches(a, b)
        return frozenset().union(*(differences(i, j) for i, j in edges))

    if adjudicate is not None:
        # Compare the two decisions *only* where both layers govern. IS TRUE
        # totalizes a whole expression, including nested negations, before
        # applying an exclusion or subtracting an overriding child domain.
        @cache
        def is_true(node):
            if node < 3:
                return 2 if node == 2 else 0
            level, edges = nodes[node]
            charge(len(edges))
            return make(level, tuple(is_true(i) for i in edges))

        invert_left, invert_right, required_count = adjudicate
        a, b, *guards = [is_true(compile_node(*tree)) for tree in trees]
        domain = 2
        for guard in guards[:required_count]:
            domain = apply("all", domain, guard)
        for i in range(required_count, len(guards), 2):
            domain = apply("all", domain, negate(apply("all", guards[i], guards[i+1])))
        a = apply("all", domain, negate(a) if invert_left else a)
        b = apply("all", domain, negate(b) if invert_right else b)
        pairs = differences(a, b)
        if not pairs:
            return "equal", None
        path = {}
        while a >= 3 or b >= 3:
            level, edges = branches(a, b)
            # Prefer a concrete non-null member when both routes work.
            choices = list(edges)
            for index in [*range(1, len(choices)), 0]:
                i, j = choices[index]
                if differences(i, j):
                    path[level], a, b = index, i, j
                    break
        row = {name: _sample(*samples[level], path.get(level, 0)) for level, name in enumerate(names)}
        if variables:
            row.update({name: row[field] for name, field in variables.items()})
        # Re-evaluate before calling the path a counterexample. In particular,
        # numeric literals can describe a larger domain than legal input rows.
        x, y, *tests = [tree.truth(row) is True for tree in expressions]
        if (not all(tests[:required_count]) or (x != invert_left) == (y != invert_right)
                or any(tests[i] and tests[i+1] for i in range(required_count, len(tests), 2))):
            raise _Limit
        return _relation(pairs), row

    if simplify:
        # Try dropping occurrences, not all copies of a repeated atom. Reprove
        # after every accepted deletion under the *original* joint partition.
        tree, ids = trees[0]
        root = compile_node(tree, ids)
        if root == 2:
            return None

        def without(node, index):
            if type(node) is int:
                return node if node != index else None
            if "not" in node:
                child = without(node["not"], index)
                return {"not": child} if child is not None else None
            op, children = next(iter(node.items()))
            kept = [v for c in children if (v := without(c, index)) is not None]
            return {op: kept} if len(kept) > 1 else kept[0] if kept else None

        for i in reversed(range(len(ids))):
            charge(len(ids))
            candidate = without(tree, i)
            if compile_node(candidate, ids) == root:
                tree = candidate
        return tree
    if omit:
        # Counterfactuals share the same domain partition, node table and
        # budget. Drop every duplicate of the same rewritten predicate.
        root = compile_node(*trees[0])
        rows = [[_key(atom) for atom in row] for row in expressions[0]]
        for key, atom in {_key(a): a for a in omit}.items():
            charge(len(trees[0][1]))
            remaining = [[k for k in row if k != key] for row in rows]
            if root == compile_node(*p.expression([row for row in remaining if row])):
                return atom
        return None
    left, right = (compile_node(*tree) for tree in trees)
    return differences(left, right)


def relation(left, right, domains=None):
    """Describe the right (candidate) function relative to the left (source)."""
    try:
        pairs = _diagram((left, right), domains or {})
    except (Refusal, ValueError, TypeError, KeyError, RecursionError, _Limit):
        return "unproved"
    return _relation(pairs)


def _relation(pairs):
    if not pairs:
        return "equal"
    gains = any(b == 2 for a, b in pairs)
    losses = any(a == 2 for a, b in pairs)
    if gains and losses:
        return "different"
    if gains or losses:
        return "wider" if gains else "narrower"
    return "unknown"  # TRUE sets agree but FALSE/UNKNOWN differ


def _formal(expressions, glossary, *, simplify=False, adjudicate=None, numeric=None, aliases=()):
    # The glossary defines logical types. A codebook is a set of labels, never
    # an assertion that all other values are impossible.
    kinds = {"number": "DECIMAL", "date": "DATE", "boolean": "BOOLEAN"}
    needed = {k for expr in expressions if expr for k in expr.referenced_terms()}
    variables = {}
    for group in aliases:
        if needed.isdisjoint(group):
            continue
        if (any(k not in glossary.terms for k in group)
                or len({glossary.terms[k].value_kind for k in group}) != 1):
            return "unknown", {}  # No proved lossless conversion between these aliases.
        needed.update(group)
        variables.update(dict.fromkeys(group, group[0]))
    domains = {key: p.domain(kinds.get(term.value_kind, "TEXT"), term.value_kind, numeric=numeric)
               for key, term in glossary.terms.items() if key in needed}
    trees = tuple(p.condition_expr(expr, domains) for expr in expressions)
    return _diagram(trees, domains, simplify=simplify, adjudicate=adjudicate, variables=variables)


def rule_relation(left: PredicateExpr, right: PredicateExpr, glossary: BusinessGlossary, *,
                  exclude_left: bool, exclude_right: bool, numeric: NumericPolicy,
                  required: list[PredicateExpr | None],
                  overrides: list[tuple[PredicateExpr | None, PredicateExpr | None]],
                  aliases: tuple[tuple[str, ...], ...] = ()) -> tuple[str, Json | None]:
    """Compare TRUE-only pass sets subject to applicability and explicit override guards."""
    expressions = (left, right, *required, *(expr for pair in overrides for expr in pair))
    try:
        return _formal(expressions, glossary, numeric=numeric, aliases=aliases,
                       adjudicate=(exclude_left, exclude_right, len(required)))
    except (Refusal, ValueError, TypeError, KeyError, RecursionError, _Limit):
        return "unknown", {} if aliases else None


def relation_expr(left: PredicateExpr | None, right: PredicateExpr | None, glossary: BusinessGlossary) -> str:
    """Prove the candidate's relation to the original, including NULL outcomes."""
    try:
        return _relation(_formal((left, right), glossary))
    except (Refusal, ValueError, TypeError, KeyError, RecursionError, _Limit):
        return "unknown"


def eliminate_redundant_atoms(expr: PredicateExpr | None, glossary: BusinessGlossary) -> PredicateExpr | None:
    """Return a smaller equivalent predicate, or the original on an inconclusive proof."""
    if expr is None:
        return None
    atoms = expr.leaves()

    def restore(node):
        if type(node) is int:
            return PredicateExpr(op="leaf", leaf=atoms[node])
        op, children = next(iter(node.items()))
        return PredicateExpr(op=op, children=[restore(v) for v in ([children] if op == "not" else children)])

    try:
        simplified = _formal((expr,), glossary, simplify=True)
        return restore(simplified) if simplified is not None else None
    except (Refusal, ValueError, TypeError, KeyError, RecursionError, _Limit):
        return expr


def equivalent(left, right):
    """True only for a proof on the full joint domain of both TSM groups."""
    return relation(left, right) == "equal"


def unsupported(groups, atoms, domains):
    """Find a rewrite not proved to affect the three-valued result."""
    try:
        return _diagram((groups,), domains, omit=atoms)
    except (Refusal, ValueError, TypeError, KeyError, RecursionError, _Limit):
        return atoms[0]

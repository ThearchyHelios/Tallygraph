"""Prove relations between TSM expressions without consulting any rows.

A field changes the truth of its atoms only at their literal boundaries. Split
the *domain* there, including NULL and the complement of every enumeration.
Use one shared decision diagram for both functions. A path selects a truth
class per field, never a separate truth assignment per atom. This preserves
dependencies between occurrences, including inequalities and negations.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from functools import cache
from operator import ge, gt, le, lt

from ..contracts import Refusal
from ..tsm import predicates as p
from ..tsm.knowledge import Test

_ORDER = {"lt": lt, "le": le, "gt": gt, "ge": ge}
# Without schema, prove equality across all compatible interpretations.
# Identity has the same literal semantics as code. Numeric storage permits
# the extra integer literals in a boolean domain.
_TYPES = [p.domain(t, k) for t, k in (("TEXT", "text"), ("TEXT", "code"),
                                      ("INT", "number"), ("DATE", "date"), ("INT", "boolean"))]
_TERMINALS = (False, None, True)


class _Limit(Exception):
    pass


def _partition(tests, spec, charge):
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


def _signatures(tests, spec, charge):
    rows = [[] for _ in tests]
    for kind in [spec] if spec else _TYPES:
        try:
            matrix = list(_partition(tests, kind, charge))
        except Refusal:
            continue
        for dest, row in zip(rows, matrix):
            dest.extend(row)
    if not rows[0]:
        raise ValueError("no compatible domain")
    return rows


def _key(atom):
    return atom["field"], atom["op"], tuple((type(v), v) for v in atom.get("values", ()))


def _diagram(expressions, domains, *, omit=()):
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
    for level, name in enumerate(sorted(grouped)):
        column = grouped[name]
        rows = _signatures(list(column.values()), domains.get(name), charge)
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

    def compile_node(tree, ids):
        if tree is None:
            return 2  # unrestricted
        if type(tree) is int:
            return leaves[ids[tree]]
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
    if not pairs:
        return "equal"
    gains = any(b == 2 for a, b in pairs)
    losses = any(a == 2 for a, b in pairs)
    if gains and losses:
        return "different"
    if gains or losses:
        return "wider" if gains else "narrower"
    return "unknown"  # TRUE sets agree but FALSE/UNKNOWN differ


def equivalent(left, right):
    """True only for a proof on the full joint domain of both TSM groups."""
    return relation(left, right) == "equal"


def unsupported(groups, atoms, domains):
    """Find a rewrite not proved to affect the three-valued result."""
    try:
        return _diagram((groups,), domains, omit=atoms)
    except (Refusal, ValueError, TypeError, KeyError, RecursionError, _Limit):
        return atoms[0]

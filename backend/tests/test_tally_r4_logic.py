"""Synthetic contracts. No row, model, trial or external service participates."""
from itertools import product

import pytest

from app.tally.host.learn_logic import relation
from app.tally.host.learn_review import equivalent
from app.tally.tsm import predicates
from app.tally.tsm.knowledge import Test as Atom


def t(field, op, *values):
    return dict(field=field, op=op, values=list(values))


A, B = t("zone", "eq", "A"), t("zone", "eq", "B")
C, D = t("mode", "eq", "C"), t("mode", "eq", "D")
G, L = t("mass", "ge", 4), t("mass", "lt", 4)
P, N = t("mass", "present"), t("mass", "is_null")


@pytest.mark.parametrize("left,right", [
    ([], [[P], [N]]),
    ([[A]], [[A, C], [A], [A]]),
    ([[A, C], [B, C]], [[C, t("zone", "in", "B", "A", "B")]]),
    ([[t("zone", "not_in", "A", "B")]], [[t("zone", "ne", "B"), t("zone", "ne", "A")]]),
    ([[G]], [[t("mass", "eq", "4.0")], [t("mass", "gt", 4)]]),
    ([[t("mass", "gt", "1/2")]], [[t("mass", "gt", ".50"), t("mass", "ge", 0)]]),
    ([[G, L]], [[t("mass", "gt", 5), t("mass", "lt", 1)]]),
    ([[t("stamp", "gt", "2033-02-28")]], [[t("stamp", "ge", "2033-03-01")]]),
])
def test_proof_is_independent_of_normal_form(left, right):
    assert equivalent(left, right) and equivalent(right, left)


@pytest.mark.parametrize("left,right,result", [
    ([[A]], [[t("zone", "in", "A", "B")]], "wider"),
    ([[G]], [[t("mass", "gt", 4)]], "narrower"),
    ([[A, C], [B, D]], [[A, D], [B, C]], "different"),
    ([[A, C], [B, D]], [[A, C], [B, D], [A, D]], "wider"),
    ([[G], [L]], [[P]], "unknown"),
    ([[G, L]], [[P, N]], "unknown"),
    ([[A]], [[t("zone", "eq", "A ")]], "different"),
    ([[A]], [[t("zone", "eq", "a")]], "different"),
    ([[t("zone", "eq", "01")]], [[t("zone", "eq", "1")]], "different"),
    ([[t("mass", "gt", "0.0000000000002")]], [[t("mass", "gt", "0.0000000000001")]], "wider"),
    ([[t("mode", "eq")]], [[t("mode", "eq")]], "unproved"),
    ([[]], [], "unproved"),
])
def test_equality_requires_all_three_outcomes(left, right, result):
    assert relation(left, right) == result
    assert not equivalent(left, right) and not equivalent(right, left)


def test_exhaustive_typed_boolean_products_match_the_existing_evaluator():
    domain = predicates.domain("BOOLEAN")
    val = [t(col, op, *args) for col in ("u", "v") for op, args in (
        ("eq", [True]), ("ne", [False]), ("is_null", []), ("present", []))]
    forms = [[], *([[x]] for x in val), *([[x, y]] for x, y in product(val[:4], val[4:])),
             *([[x], [y]] for x, y in product(val[:4], val[4:]))]

    def table(expr):
        tree, terms = predicates.expression(expr)
        atoms = [Atom.model_validate(a) for a in terms]
        return [predicates.evaluate(tree, lambda i: predicates.compare(atoms[i], row[atoms[i].field], domain))
                for pair in product([True, False, None], repeat=2) for row in [dict(zip("uv", pair))]]

    tables = list(map(table, forms))
    for i, left in enumerate(forms):
        for j, right in enumerate(forms):
            assert (relation(left, right, {"u": domain, "v": domain}) == "equal") == (tables[i] == tables[j])


def test_many_shared_terms_do_not_require_expanding_the_row_cross_product():
    required = [t(f"sensor_{i}", "eq", "ready") for i in range(30)]
    expanded = [[v, *required] for v in (A, B)]
    compressed = [[*reversed(required), t("zone", "in", "B", "A")]]
    assert equivalent(expanded, compressed)
    expanded[1].pop()
    assert not equivalent(expanded, compressed)


def test_proof_bound_and_invalid_structure_are_inconclusive():
    large = [[t(f"p{i}", "eq", "a")] for i in range(33)]
    for value in [None, {}, (), large, [[{}]], [[t("sensor", "gt", "not_numeric")]]]:
        assert not equivalent(value, value)

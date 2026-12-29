"""Independent truth tables against the typed compiler and membership interpreter."""
from decimal import Decimal
from itertools import product

import pytest
from pydantic import ValidationError

from app.tally.contracts import Refusal
from app.tally.tse import qualified
from app.tally.tsm import predicates
from app.tally.tsm.knowledge import Input, Test as Atom
from tests.tally_logic_samples import _rank, _rows, direction, tree


def t(field, op, *values):
    return dict(field=field, op=op, values=list(values))


A, B = t("zone", "eq", "A"), t("zone", "eq", "B")
C, D = t("mode", "eq", "C"), t("mode", "eq", "D")
G, L = t("mass", "ge", 4), t("mass", "lt", 4)
P, N = t("mass", "present"), t("mass", "is_null")
TYPES = dict(zone="TEXT", mode="TEXT", mass="DECIMAL", stamp="DATE")


def typed(expr):
    return Input.model_validate(dict(op="count", where=expr), strict=True).where


def oracle(expr):
    # Only the independent decimal oracle needs a decimal expansion. Pass the
    # original spelling (including exact fractions) unchanged to both engines.
    def decimal(v):
        if isinstance(v, str) and "/" in v:
            numerator, denominator = v.split("/")
            return Decimal(numerator) / Decimal(denominator)
        return v

    return tree([[dict(term, values=[decimal(v) for v in term["values"]])
                  if term["field"] == "mass" else term for term in branch] for branch in expr])


def checked(expr, columns, rows):
    raw = typed(expr)
    domains = {k: predicates.domain(v) for k, v in columns.items()}
    compiled = predicates.condition(raw, domains)
    reference = oracle(expr)
    result = []
    for row in rows:
        expected = _rank(reference, row, columns)
        truth = compiled.truth(row)
        assert truth is (False, None, True)[expected]
        if truth is None:
            with pytest.raises(Refusal) as error:
                qualified.matches(raw, row, domains)
            assert error.value.code == "unknown_membership"
        else:
            assert qualified.matches(raw, row, domains) is truth
        result.append((False, None, True).index(truth))
    return result


def tables_for(left, right):
    rows = _rows(TYPES, [oracle(left), oracle(right)])
    return checked(left, TYPES, rows), checked(right, TYPES, rows)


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
    before, after = tables_for(left, right)
    assert direction(before, after) == direction(after, before) == "equal"
    assert before == after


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
    if result == "unproved":
        with pytest.raises(ValidationError):
            typed(left)
        if left == right:
            with pytest.raises(ValidationError):
                typed(right)
        else:
            assert checked(right, TYPES, [{}]) == [2]
        return
    before, after = tables_for(left, right)
    assert before != after and direction(before, after) == result
    assert direction(after, before) == {"wider": "narrower", "narrower": "wider"}.get(result, result)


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
    rows = [dict(zip("uv", pair)) for pair in product([True, False, None], repeat=2)]
    ranks = [checked(expr, dict(u="BOOLEAN", v="BOOLEAN"), rows) for expr in forms]
    assert len(forms) == 41 and len(rows) == 9
    for i, left in enumerate(ranks):
        assert [(False, None, True)[v] for v in left] == tables[i]
        for j, right in enumerate(ranks):
            assert (direction(left, right) == "equal") == (tables[i] == tables[j])


def test_many_shared_terms_do_not_require_expanding_the_row_cross_product():
    required = [t(f"sensor_{i}", "eq", "ready") for i in range(30)]
    expanded = [[v, *required] for v in (A, B)]
    compressed = [[*reversed(required), t("zone", "in", "B", "A")]]
    columns = dict.fromkeys(["zone", *(term["field"] for term in required)], "TEXT")
    # AND on the shared prefix has only three outcomes. Cover every location
    # of a decisive or unknown term, then vary the last sensor separately.
    ready = {term["field"]: "ready" for term in required}
    prefixes = [ready, *({**ready, term["field"]: value}
                         for term in required[:-1] for value in ("off", None))]
    rows = [dict(prefix, zone=zone, sensor_29=last)
            for prefix, zone, last in product(prefixes, ("A", "B", "other", None), ("ready", "off", None))]
    reference = checked(compressed, columns, rows)
    assert checked(expanded, columns, rows) == reference
    expanded[1].pop()
    changed = checked(expanded, columns, rows)
    assert direction(reference, changed) == "wider"
    witness = rows.index(dict(ready, zone="B", sensor_29="off"))
    assert (reference[witness], changed[witness]) == (0, 2)


def test_proof_bound_and_invalid_structure_are_inconclusive():
    large = [[t(f"p{i}", "eq", "a")] for i in range(33)]
    for value in [None, {}, (), large, [[{}]]]:
        with pytest.raises(ValidationError):
            typed(value)
    assert len(typed(large[:-1])) == 32
    with pytest.raises(Refusal) as malformed:
        predicates.literals(typed([[t("sensor", "gt", "not_numeric")]])[0][0], predicates.domain("DECIMAL"))
    assert malformed.value.code == "not_numeric"
    assert checked([[t("sensor", "gt", "0")]], {"sensor": "DECIMAL"},
                   [dict(sensor=v) for v in (-1, 1, None)]) == [0, 2, 1]

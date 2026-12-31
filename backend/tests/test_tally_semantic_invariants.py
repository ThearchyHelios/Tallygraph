"""Small counterfactual checks independent of prompts, customer data and SQL."""
from itertools import product

import pytest

from app.tally.contracts import Refusal
from app.tally.tae.probes import assess
from app.tally.tse.qualified import matches
from app.tally.tse.request import parse
from app.tally.tsm.knowledge import Test as Atom
from app.tally.tsm.predicates import compare, domain, evaluate, normalize


def test_local_and_query_predicates_share_unknown_and_negation():
    a, b, c = (dict(field=k, op="eq", values=["v"]) for k in "abc")
    groups = normalize({"all": [{"not": {"any": [a, b]}}, c]})
    rule = [[Atom(**atom) for atom in group] for group in groups]
    tree = parse(["not", "open", 0, "or", 1, "close", "and", 2])
    for values in product([True, False, None], repeat=3):
        x, y, z = values
        expected = False if x or y or z is False else True if x is False and y is False and z is True else None
        assert evaluate(tree, lambda i: values[i]) is expected
        row = dict(zip("abc", ({True: "v", False: "x", None: None}[v] for v in values)))
        if expected is None:
            with pytest.raises(Refusal, match="条件"):
                matches(rule, row)
        else:
            assert matches(rule, row) is expected
    for malformed in ([0, 1], [0, "or", 1, "and", 2], ["not"], ["open", 0]):
        with pytest.raises(Refusal):
            parse(malformed)


def test_domains_fix_the_order_and_equality_relation():
    def check(kind, val, const, op):
        return compare(Atom(field="x", op=op, values=[const]), val, domain("TEXT", kind))

    for kind, val, const in [("number", "01.00", 1), ("date", "2025-12-31", "2025-12-31")]:
        for op in ("eq", "le", "ge", "in"):
            assert check(kind, val, const, op)
        for op in ("ne", "lt", "gt", "not_in"):
            assert not check(kind, val, const, op)
    assert not check("code", "01", "1", "eq")
    assert check("boolean", "true", True, "eq")
    for args in [("code", "09", "8", "le"), ("boolean", "1", True, "eq"),
                 ("date", "2025-02-30", "2025-03-01", "lt"), ("number", "2", True, "eq")]:
        with pytest.raises(Refusal):
            check(*args)


def test_evidence_requires_an_approved_direction_and_closed_dependencies():
    def observation(key, role, outcome, approval="signed"):
        return {"approval": approval, "test_id": key, "links": [role], "required": [["a", "b"]],
                "origin": "one", "probe": {"expect": ["yes"], "condition": {"field": key}}, "finding": outcome}

    def status(*steps):
        return assess(["H"], steps)[0]["status"]

    a = observation("a", "necessary", "yes")
    b = observation("b", "necessary", "yes")
    pending = observation("b", "necessary", "unknown")
    absent = observation("b", "necessary", "no")
    enough = observation("c", "sufficient", "yes")
    assert status(a, b) == status(a, pending, enough) == "unresolved"
    assert status(a, b, enough) == "supported"
    assert status(a, absent) == "contradicted"
    assert status(a, absent, enough) == "conflict"
    assert status({**absent, "approval": None}) == "unresolved"
    assert status(observation("c", "association", "no")) == "unresolved"
    assert status(observation("c", "sufficient", "no")) == "unresolved"
    assert assess(["H"], [a, b, enough, enough])[0]["for"] == ["one"]


def test_repeat_observation_closes_the_same_proposition_only():
    def item(key, field, outcome, link="necessary", origin="A"):
        return {"approval": "review", "test_id": key, "links": [link], "required": [["p", "q"]],
                "origin": origin, "probe": {"expect": ["yes"], "condition": {"field": field}}, "finding": outcome}

    def verdict(*steps):
        return assess(["H"], steps)[0]

    pending = item("p", "a", "unknown")
    other = item("q", "a", "yes")
    sufficient = item("s", "b", "yes", "sufficient")
    first = [pending, other, sufficient]
    assert verdict(*first)["unresolved"] == ["p"]
    repeat = item("p", "different", "yes")
    assert verdict(*first, repeat)["status"] == "supported"
    negative = item("p", "another", "no", origin="B")
    assert verdict(other, negative)["status"] == "contradicted"
    assert verdict(*first, repeat, negative)["conflicts"] == ["p"]
    assert verdict(*first, repeat, {**negative, "approval": None})["status"] == "supported"
    linked = [{**sufficient, "origin": o, "lineage": ids}
              for o, ids in (("A", ["1"]), ("B", ["2"]), ("C", ["1", "2"]))]
    assert len(verdict(other, repeat, *linked)["for"]) == 1


def test_v2_mdd_trees_share_domains_and_preserve_null_outcomes():
    from app.tally.tsm.logic import eliminate_redundant_atoms, relation_expr
    from app.tally.v2_contracts import BusinessGlossary, GlossaryTerm, PredicateExpr, PredicateLeaf

    glossary = BusinessGlossary(terms={
        key: GlossaryTerm(term_id=key, display_name="金额", kind="measure", value_kind="number")
        for key in ("order.amount", "discount")
    })

    def atom(op, *values, field="order.amount"):
        return PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id=field, op=op, values=list(values)))

    def tree(op, *children):
        return PredicateExpr(op=op, children=list(children))

    def compare(left, right):
        return relation_expr(left, right, glossary)

    a, b = atom("gt", 1), atom("le", "3.25", field="discount")
    assert compare(tree("not", tree("any", a, b)), tree("all", tree("not", a), tree("not", b))) == "equal"
    assert compare(tree("any", atom("lt", 2), atom("eq", "2.00")), atom("le", 2)) == "equal"
    assert compare(atom("eq", "1/2"), atom("in", ".5")) == "equal"
    assert compare(a, atom("ge", 1)) == "wider"
    assert compare(None, a) == "narrower"
    assert compare(a, b) == "different"
    # TRUE on the same values. At NULL the left side is UNKNOWN and the right is FALSE.
    assert compare(tree("any", a, tree("not", a)), atom("present")) == "unknown"
    assert compare(atom("eq", 1, field="unregistered"), a) == "unknown"
    redundant = tree("all", a, a, atom("ge", 1))
    assert eliminate_redundant_atoms(redundant, glossary) == a
    assert eliminate_redundant_atoms(tree("any", atom("is_null"), atom("present")), glossary) is None
    assert len(redundant.children) == 3


def test_v2_numeric_ingest_precedes_membership_and_reduction():
    from fractions import Fraction

    from app.tally.tsm.predicates import quantize_numeric, storage
    from app.tally.v2_contracts import NumericPolicy

    for name in ("INT2", "INT4", "INT8", "MONEY", "DEC(10,2)", "FIXED(18, 6)"):
        assert storage(name) == "number"
    for name in ("UUID", "BPCHAR", "CHARACTER(12)", "TIME", "TIME(6) WITHOUT TIME ZONE"):
        assert storage(name) == "text"
    for name in ("INT8 garbage", "UUID(fake)", "TIME ZONE", "DOUBLE PRECISION"):
        with pytest.raises(Refusal):
            storage(name)
    even = NumericPolicy(mode="bounded_decimal", decimal_scale=2)
    up = NumericPolicy(mode="bounded_decimal", decimal_scale=2, rounding="HALF_UP")
    assert quantize_numeric(-1.005, even) == -1
    assert quantize_numeric(-1.005, up) == Fraction(-101, 100)
    assert quantize_numeric("1.015", even) == Fraction(102, 100)
    typed = domain("FLOAT8", numeric=up)
    threshold = Atom(field="amount", op="gt", values=["1.005"])
    rows = [1.005, 1.005, 1.004]
    assert sum(typed.read(v) for v in rows if compare(threshold, v, typed)) == Fraction(202, 100)
    assert not compare(threshold, 1.005, domain("DOUBLE PRECISION", numeric=even))
    for raw in (1.01, float("nan"), float("inf")):
        with pytest.raises(Refusal):
            quantize_numeric(raw, NumericPolicy())
    with pytest.raises(Refusal):
        typed.read(1.03, literal=True)
    with pytest.raises(Refusal):
        quantize_numeric(float("inf"), up)

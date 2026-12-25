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

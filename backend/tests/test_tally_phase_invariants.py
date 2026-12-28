"""Public algebraic checks for the two stage-one contracts, not the private evaluation set."""
from __future__ import annotations

from copy import deepcopy
from itertools import product

import pytest

from app.tally.host import learn_obligation_core as core


def data(group, independent, shared):
    binding = dict(target="T", purpose="P", scope="S", period="W", grain="G", atom="A")
    def leaf(key):
        return {"need": key, "role": "observed"}

    def conjunction(a, b):
        return dict(op="ALL", independent=independent, children=[a, b])

    def alternative(a, b):
        return dict(op="ANY", independent=False, children=[a, b])

    a, b, c = map(leaf, "abc")
    expr = (conjunction(a, alternative(b, c)) if group == 0
            else alternative(conjunction(a, b), c))
    control = dict(id="rule", **binding, expr=expr)
    locations = [dict(id="use", **binding)]
    evidence = [dict(id=f"e{x}", control="rule", need=x, role="observed",
                     origin=("a" if shared and x == "b" else x),
                     source=f"v-{x}", start=2, end=7, active=True) for x in "abc"]
    return dict(version="v", coverage="closed", controls=[control], evidence=evidence), locations


def quotes(present):
    return [dict(use="use", source=f"v-{x}", start=2, end=7)
            for x, flag in zip("abc", present) if flag]


@pytest.mark.parametrize("group,independent,shared", list(product(range(2), (False, True), (False, True))))
def test_reference_variation_preserves_each_occurrence(group, independent, shared):
    registration, uses = data(group, independent, shared)
    initial = deepcopy((registration, uses))
    fixed = core.plan(registration, uses)
    assert fixed["instances"] == [dict(control="rule", use="use", expr=registration["controls"][0]["expr"])]
    for a, b, c in product((False, True), repeat=3):
        cited = quotes((a, b, c))
        # Compute the two truth tables without consulting the production planner.
        b_usable = b and not (shared and independent)
        expected = (a and (b_usable or c)) if group == 0 else ((a and b_usable) or c)
        for variant in (cited, cited[::-1], cited + cited, [dict(q, start=3, end=6) for q in cited]):
            out = core.check(registration, uses, variant)
            assert out["plan"] == fixed
            assert out["ready"] is expected
        for invalid in (None, [{}], [dict(q, start=1) for q in cited],
                        [dict(q, source="unversioned") for q in cited],
                        [dict(q, use="unknown") for q in cited]):
            out = core.check(registration, uses, invalid)
            assert out["plan"] == fixed and out["ready"] is False
    assert (registration, uses) == initial


@pytest.mark.parametrize("change", ["revoked", "unknown", "omitted", "moved", "extra"])
def test_withdrawal_or_coverage_gap_does_not_hide_unproved_control(change):
    registration, uses = data(0, True, False)
    cited = quotes((True, True, True))
    assert core.check(registration, uses, cited)["ready"]
    if change == "revoked":
        registration["evidence"][0]["active"] = False
    elif change == "unknown":
        registration["coverage"] = "unknown"
    elif change == "omitted":
        del registration["evidence"][0]
    elif change == "moved":
        uses[0]["period"] = "W2"
    else:
        uses.append(dict(uses[0], id="elsewhere"))
    planned = core.plan(registration, uses)
    for current in (cited, cited[1:], [], [dict(q, end=9) for q in cited]):
        result = core.check(registration, uses, current)
        assert result["plan"] == planned
        assert result["plan"]["instances"][0]["control"] == "rule"
        assert result["ready"] is False

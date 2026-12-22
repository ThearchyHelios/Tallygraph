"""Independent outcomes and edge cases for frozen integer-count worksheets."""
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace

import pytest

from app.monitoring import scenario_math as calc


def compare(n=112, d=180, low=3, high=6, cap=6, target="66", step=1, **more):
    baseline = {"numerator": n, "denominator": d, "fact_bundle": "sealed", "display": f"{100*n/d:.2f}"}
    control = {"step": step, "maximum": cap, "source": "approved reference"}
    request = SimpleNamespace(low=low, high=high, target=target, costs=None, resources=[], priority="quantity")
    return calc.compare(baseline, control, vars(request) | more, "sheet")


@pytest.mark.parametrize("args,expected,delta", [
    ((), ["62.22", "63.89", "65.56"], ["0.00", "1.67", "3.33"]),
    ((80, 100, 4, 8, 8, "89"), ["80.00", "84.00", "88.00"], ["0.00", "4.00", "8.00"]),
])
def test_exact_industries(args, expected, delta):
    report = compare(*args)
    assert [plan["value"] for plan in report["options"]] == expected
    assert [plan["delta_pp"] for plan in report["options"]] == delta
    assert all(plan["cost"] is None for plan in report["options"])
    assert report["worksheet"]["parameters"][0]["provenance"] == "measured"
    assert report["worksheet"]["parameters"][-1]["provenance"] == "assumption"
    assert report["sensitivity"]["label"] == "假设范围"


def test_inverse_certificate_and_rounding_trap(monkeypatch):
    result = compare()
    assert result["goal"]["required_increment"] == 7
    assert result["goal"]["required_total"] == 119
    assert not result["goal"]["reachable"]
    assert result["goal"]["shortfall"] == 1
    # 65.555... displays 65.56 but does not reach an exact 65.56.
    rounded = compare(target="65.56")
    assert not rounded["options"][2]["meets_target"]
    assert rounded["goal"]["required_increment"] == 7
    # Independent brute force including non-unit steps and a target already satisfied.
    for goal in ("0", "44", "63.1234", "77.0707", "86.9", "98"):
        r = compare(n=43, d=97, low=4, high=6, cap=42, target=goal, step=2)
        answer = next(x for x in range(0, 100, 2) if Fraction(100*(43+x),97) >= Fraction(goal))
        assert r["goal"]["required_increment"] == answer
        assert r["goal"]["reachable"] == (answer <= 42)
    monkeypatch.setattr(calc, "required_increment", lambda *_: 5)
    with pytest.raises(ValueError, match="回代"):
        compare()


def test_shared_resources_conflicts_scope_and_costs():
    material = {"id": "shift", "quantity": 3, "exclusive_group": None}
    row = dict(material, option="low")
    r = compare(resources=[row, row, dict(material, option="high", quantity=6)])
    assert r["options"][1]["feasible"] and r["options"][2]["feasible"]
    assert r["options"][1]["deduplicated"] == 1
    r = compare(resources=[dict(row, exclusive_group="G"), dict(row, id="shift2", exclusive_group="G")])
    assert not r["options"][1]["feasible"] and "互斥" in " ".join(r["options"][1]["violations"])
    assert not compare(high=7)["options"][2]["feasible"]
    assert not compare(step=2)["options"][1]["feasible"]
    assert compare(costs={"unit_price":"3.5"})["options"][1]["cost"] is None
    r = compare(costs={"unit_price":"3.5","currency":"CNY","source":"报价","basis":"每件","period":"本期"})
    assert r["options"][1]["cost"] == "10.50"
    assert r["options"][2]["cost"] == "21.00"
    assert compare(n=112, d=200)["options"][0]["value"] == "56.00"
    assert Decimal(r["options"][1]["delta_pp"]) + Decimal("62.22") == Decimal("63.89")

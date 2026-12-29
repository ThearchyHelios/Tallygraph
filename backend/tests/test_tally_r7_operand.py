"""Independent numerator, denominator and population support on exact synthetic inputs."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning
from tests.m6_evidence import coordinates, damaged, invalid, no_independent_basis, rejected, run
from tests.m6_interviews import interview, wire  # noqa: F401


COLUMNS = dict(depot=list("CCCD"), zone=list("WEWE"), fuel_kwh=[2, 5, 7, 11], route_km=[10, 20, 30, 40],
               venue=list("NNNS"), ticket_class=list("ABAB"), seats=[3, 6, 9, 12])


def term(field, where=None):
    return dict(op="sum" if field else "count", field=field, where=where)


def measure(side, quote, **kwargs):
    return dict(slot=side, kind="measure", quote=quote, **kwargs)


def condition(side, test):
    return dict(slot=side + "." + test["field"], kind="condition", op=test["op"],
                values=test["values"], quote=test["field"] + "=" + str(test["values"][0]))


def amounts(saved, left, right, population=4):
    result, = saved.results
    assert result["proof"]["complete"] and result["proof"]["population"] == population
    assert [result["inputs"][s]["value"] for s in ("left", "right")] == [str(left), str(right)]
    assert all(result["inputs"][s]["precision"] == "exact" for s in ("left", "right"))


async def study(flow, text, left, right, claims, *, population=None, quote=None, **notes):
    link = dict(day="work_day", keys=["serial"])
    plan = dict(name="合成比率", unit="", axes={}, fact=dict(table="T1", **link), roster=dict(table="T2", **link),
                variants=[dict(meaning="合成比率", quote=quote or text, left=left, right=right, population=population)],
                grounding=dict(version=1, claims=claims), **notes)
    with active_learning.without_hints():
        before = await flow.begin(text, plan, COLUMNS, day="work_day", key="serial", tables=("entries", "register"))
    no_independent_basis(before)
    assert before.state["hint_receipt"]["enabled"] is False
    for claim in before.state["grounding"]["claims"]:
        coordinates(before, claim["quote"], claim.get("start"))
    return before


@pytest.mark.parametrize("text,left,right,side,common,extra", [
    ("总体只计 depot=C。分子合计总体的 fuel_kwh，排除 zone=E 的记录。分母合计 route_km。",
     "fuel_kwh", "route_km", "left", ("depot", "C"), ("zone", "ne", "E")),
    ("分母合计总体的 seats，仅纳入 ticket_class=A 的记录。分子计数。总体只计 venue=N。",
     None, "seats", "right", ("venue", "N"), ("ticket_class", "eq", "A")),
])
async def test_population_source_does_not_take_the_components_qualification(interview, text, left, right, side, common, extra):
    pop = dict(field=common[0], op="eq", values=[common[1]])
    test = dict(field=extra[0], op=extra[1], values=[extra[2]])
    claims = [condition("population", pop), condition(side, test)]
    saved = await study(interview, text, term(left, test if side == "left" else None),
                        term(right, test if side == "right" else None), claims, population=pop)
    amounts(saved, *(9, 60) if side == "left" else (3, 12), population=3)
    reversed_claims = dict(interview.plan, grounding=dict(version=1, claims=claims[::-1]))
    assert active_learning.candidate(saved.state, reversed_claims)["proposal"] == saved.state["proposal"]
    for target in {"left", "right", "population"} - {side}:
        changed = deepcopy(interview.plan)
        rule = changed["variants"][0]
        rule[side]["where"] = None
        if target == "population":
            rule["population"] = {"all": [pop, test]}
        else:
            rule[target]["where"] = test
        invalid(saved, changed, message="引文声明")
    opposite = deepcopy(interview.plan)
    opposite["variants"][0][side]["where"]["op"] = "eq" if test["op"] == "ne" else "ne"
    invalid(saved, opposite, message="引文声明")


@pytest.mark.parametrize("subject", ["总体只纳入", "记录资格为"])
async def test_new_record_subject_retains_population_scope(interview, subject):
    text = f"分子合计总体的 fuel_kwh，{subject} zone=E。分母合计 route_km。"
    test = dict(field="zone", op="eq", values=["E"])
    saved = await study(interview, text, term("fuel_kwh"), term("route_km"),
                        [condition("population", test)], population=test)
    amounts(saved, 16, 60, 2)
    wrong = deepcopy(interview.plan)
    wrong["variants"][0].update(population=None, left=term("fuel_kwh", test))
    invalid(saved, wrong, message="引文声明")
    wrong["grounding"]["claims"] = [condition("left", test)]
    moved = await run(interview, text, wrong)
    amounts(moved, 16, 100)
    assert moved.results[0]["inputs"]["right"]["members"] != saved.results[0]["inputs"]["right"]["members"]


@pytest.mark.parametrize("text,left,right,side", [
    ("分子合计 fuel_kwh。分母合计 route_km。", "fuel_kwh", "route_km", "left"),
    ("分母为 seats 之和。分子计数。", None, "seats", "right"),
])
async def test_cite_the_whole_operand_of_an_active_reduction(interview, text, left, right, side):
    column = left if side == "left" else right
    claim = measure(side, column, field=column)
    before = await study(interview, text, term(left), term(right), [claim])
    amounts(before, *(25, 100) if left else (4, 30))
    inputs, original = coordinates(before, column)
    rejected(inputs, original, "wrong_value", value=column[:-1])
    for bad in (dict(claim, field="serial"), dict(claim, table="T2"),
                dict(claim, slot="right" if side == "left" else "left")):
        invalid(before, dict(interview.plan, grounding=dict(version=1, claims=[bad])))
    damaged(before, lambda state: state["grounding"]["claims"][0].update(quote=column[:-1]))


async def test_same_field_in_another_component_or_history_is_not_the_operand(interview):
    current = "现行分子合计 fuel_kwh，排除 zone=E 的记录。分母合计 fuel_kwh。"
    text = "旧版分子合计 fuel_kwh。" + current
    test = dict(field="zone", op="ne", values=["E"])
    start = text.index("fuel_kwh", text.index("现行"))
    claim = measure("left", "fuel_kwh", field="fuel_kwh", start=start)
    denominator = measure("right", "fuel_kwh", field="fuel_kwh", start=text.rindex("fuel_kwh"))
    before = await study(interview, text, term("fuel_kwh", test), term("fuel_kwh"),
                         [condition("left", test), claim, denominator], quote=current,
                         aside=[dict(quote="旧版分子合计 fuel_kwh。", reason="历史说明")])
    amounts(before, 9, 25)
    assert [c["start"] for c in before.state["grounding"]["claims"][1:]] == [start, text.rindex("fuel_kwh")]
    for wrong in (text.index("fuel_kwh"), text.rindex("fuel_kwh")):
        assert wrong != start
        damaged(before, lambda state: state["grounding"]["claims"][1].update(start=wrong))
    inputs, ref = coordinates(before, "fuel_kwh", start)
    for bad in ("分子合计", "zone"):
        rejected(inputs, ref, "wrong_value", value=bad)


async def test_filter_and_reduction_on_same_column_need_their_own_offsets(interview):
    text = "分子 fuel_kwh>=5 合计 fuel_kwh。分母合计 route_km。"
    test = dict(field="fuel_kwh", op="ge", values=[5])
    check = dict(kind="condition", slot="left.fuel_kwh", op="ge", values=[5],
                 quote="fuel_kwh>=5", start=text.index("fuel_kwh"))
    claim = measure("left", "fuel_kwh", field="fuel_kwh", start=text.rindex("fuel_kwh"))
    saved = await study(interview, text, term("fuel_kwh", test), term("route_km"), [claim, check])
    amounts(saved, 23, 100)
    assert saved.results[0]["inputs"]["left"]["support"] == 3
    assert check["start"] + len(check["quote"]) < claim["start"]
    wrong = dict(check, start=claim["start"])
    invalid(saved, dict(interview.plan, grounding=dict(version=1, claims=[claim, wrong])), message="原文")
    damaged(saved, lambda state: state["grounding"]["claims"][0].update(start=check["start"]))
    damaged(saved, lambda state: state["grounding"]["claims"][0].pop("start"))


@pytest.mark.parametrize("definition,citation", [
    ("分子计数。只计 ticket_class=A 的记录。", "计数"),
    ("分子只计 ticket_class=A 的记录条数。", "分子只计 ticket_class=A 的记录条数"),
])
async def test_count_and_component_qualification_can_be_cited_separately(interview, definition, citation):
    text = definition + "分母合计 seats。"
    test = dict(field="ticket_class", op="eq", values=["A"])
    claims = [measure("left", citation, op="count"), condition("left", test),
              measure("right", "seats", field="seats", op="sum")]
    before = await study(interview, text, term(None, test), term("seats"), claims)
    amounts(before, 2, 30)
    inputs, source = coordinates(before, citation)
    assert [c["kind"] for c in before.state["grounding"]["claims"]] == ["measure", "condition", "measure"]
    for bad in ("ticket_class=A", "合计 seats"):
        rejected(inputs, source, "wrong_value", value=bad)
    invalid(before, dict(interview.plan, grounding=dict(version=1, claims=[dict(claims[2], slot="left")])))


async def test_component_use_without_source_arithmetic_does_not_create_a_count(interview):
    text = "分子只计 ticket_class=A 的记录。分母合计 seats。"
    test = dict(field="ticket_class", op="eq", values=["A"])
    first = await study(interview, text, term(None, test), term("seats"),
                        [condition("left", test), measure("right", "合计 seats", field="seats")],
                        issues=[dict(kind="material", slot="left", quote="分子只计 ticket_class=A 的记录")])
    amounts(first, 2, 30)
    assert not any(c["slot"] == "left" and c["kind"] == "measure" for c in first.state["grounding"]["claims"])
    assert any(g["reason"] == "unverified_notice" for g in first.state["inquiry"]["gaps"])
    damaged(first, lambda state: state["grounding"]["claims"].append(measure("left", text)))


async def test_measure_locator_cannot_reintroduce_exempt_or_unscoped_inputs(interview):
    for heading in ("分子", ""):
        text = f"{heading}合计 fuel_kwh。分母合计 route_km。"
        plan = dict(name="合成比率", unit="", axes={}, fact=dict(table="T1", day="work_day", keys=["serial"]),
                    roster=dict(table="T2", day="work_day", keys=["serial"]),
                    variants=[dict(meaning="合成比率", quote=text, left=term("fuel_kwh"), right=term("route_km"))],
                    grounding=dict(version=1, claims=[measure("right", "route_km", field="route_km")]),
                    issues=[dict(kind="material", slot="left", quote=heading+"合计 fuel_kwh")])
        if heading:
            plan["aside"] = [dict(quote="分子合计 fuel_kwh", reason="排除范围待核")]
            interview.plan = plan
            with active_learning.without_hints():
                first = await interview.begin(text, plan, COLUMNS, day="work_day", key="serial")
        else:
            first = await run(interview, text, plan)
        amounts(first, 25, 100)
        assert first.state["notices"][0]["slot"] == "left"
        assert [c["slot"] for c in first.state["grounding"]["claims"]] == ["right"]
        damaged(first, lambda state: state["grounding"]["claims"].append(measure("left", "fuel_kwh")))

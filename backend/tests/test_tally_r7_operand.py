"""Synthetic component scopes and citations at the original operand offsets."""
from types import SimpleNamespace

import pytest

from app.tally.host import agent, learn_protocol
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review
from app.tally.host.learn_sources import Sources
from app.tally.host.learning import validate_proposal


def study(text, left, right, *, population=None, quote=None):
    columns = dict(work_day="DATE", serial="TEXT", depot="TEXT", zone="TEXT", fuel_kwh="INT",
                   route_km="INT", venue="TEXT", ticket_class="TEXT", seats="INT")
    tables = {"T1": dict(table="entries", columns=columns)}
    data = dict(object="synthetic", materials=text, tables=tables)
    book = Sources(data)
    turn = SimpleNamespace(uid="synthetic", actor="local", revision=1, incoming=None)
    review = Review(book, Knowledge(data, turn, book))
    review.discover([])
    rule = dict(quote=quote or text, meaning="合成比率", left=left, right=right, population=population)
    raw = dict(name="合成比率", unit="", axes={}, variants=[rule],
               fact=dict(table="T1", day="work_day", keys=["serial"]))
    return review, validate_proposal(raw, tables, text)


def term(field, where=None):
    return dict(op="sum" if field else "count", field=field, where=where)


def measure(side, quote, **kwargs):
    return dict(slot=side, kind="measure", quote=quote, **kwargs)


def condition(side, test):
    return dict(slot=side + "." + test["field"], kind="condition", op=test["op"],
                values=test["values"], quote=test["field"] + "=" + test["values"][0])


def bind(review, answer, *claims):
    book = review.book
    prepared = learn_protocol.prepare(book, answer["proposal"], dict(version=1, claims=claims),
                                      needs=review.operative)
    assert [book.read(c["ref"]) for c in prepared[0]] == [c["quote"] for c in claims]
    return learn_protocol.finish(book, answer, prepared, review=review)


@pytest.mark.parametrize("text,left,right,side,common,extra", [
    ("总体只计 depot=C。分子合计总体的 fuel_kwh，排除 zone=E 的记录。分母合计 route_km。",
     "fuel_kwh", "route_km", "left", ("depot", "C"), ("zone", "ne", "E")),
    ("分母合计总体的 seats，仅纳入 ticket_class=A 的记录。分子计数。总体只计 venue=N。",
     None, "seats", "right", ("venue", "N"), ("ticket_class", "eq", "A")),
])
def test_population_source_does_not_take_the_components_qualification(text, left, right, side, common, extra):
    pop = dict(field=common[0], op="eq", values=[common[1]])
    test = dict(field=extra[0], op=extra[1], values=[extra[2]])

    def proposal(target, clause=test):
        return study(text, term(left, clause if target == "left" else None),
                     term(right, clause if target == "right" else None),
                     population=dict(all=[pop, clause]) if target == "population" else pop)

    review, answer = proposal(side)
    assert not review.check(answer, {})
    claims = [condition("population", pop), condition(side, test)]
    assert bind(review, answer, *claims)
    assert bind(review, answer, *reversed(claims))
    for target in {"left", "right", "population"} - {side}:
        wrong, plan = proposal(target)
        assert wrong.check(plan, {})
        with pytest.raises(agent.Repair):
            bind(wrong, plan, claims[0], condition(target, test))
    opposite = dict(test, op="eq" if test["op"] == "ne" else "ne")
    wrong, plan = proposal(side, opposite)
    assert wrong.check(plan, {})
    with pytest.raises(agent.Repair):
        bind(wrong, plan, claims[0], condition(side, opposite))


@pytest.mark.parametrize("subject", ["总体只纳入", "记录资格为"])
def test_new_record_subject_retains_population_scope(subject):
    text = f"分子合计总体的 fuel_kwh，{subject} zone=E。分母合计 route_km。"
    test = dict(field="zone", op="eq", values=["E"])
    review, answer = study(text, term("fuel_kwh"), term("route_km"), population=test)
    assert not review.check(answer, {})
    wrong, plan = study(text, term("fuel_kwh", test), term("route_km"))
    assert wrong.check(plan, {})


@pytest.mark.parametrize("text,left,right,side", [
    ("分子合计 fuel_kwh。分母合计 route_km。", "fuel_kwh", "route_km", "left"),
    ("分母为 seats 之和。分子计数。", None, "seats", "right"),
])
def test_cite_the_whole_operand_of_an_active_reduction(text, left, right, side):
    review, answer = study(text, term(left), term(right))
    column = left if side == "left" else right
    claim = measure(side, column, field=column)
    assert bind(review, answer, claim)
    assert not review.check(answer, {})
    for bad in (dict(claim, quote=column[:-1]), dict(claim, field="serial"),
                dict(claim, table="T2"), dict(claim, slot="right" if side == "left" else "left")):
        with pytest.raises(agent.Repair):
            bind(review, answer, bad)


def test_same_field_in_another_component_or_history_is_not_the_operand():
    current = "现行分子合计 fuel_kwh，排除 zone=E 的记录。分母合计 fuel_kwh。"
    text = "旧版分子合计 fuel_kwh。" + current
    test = dict(field="zone", op="ne", values=["E"])
    review, answer = study(text, term("fuel_kwh", test), term("fuel_kwh"), quote=current)
    claim = measure("left", "fuel_kwh", start=text.index("fuel_kwh", text.index("现行")))
    other = condition("left", test)
    for bad in (dict(claim, start=text.index("fuel_kwh")), dict(claim, start=text.rindex("fuel_kwh")),
                measure("left", "分子合计", start=text.index("分子合计", text.index("现行"))),
                measure("left", "zone")):
        with pytest.raises(agent.Repair):
            bind(review, answer, bad, other)
    assert bind(review, answer, other, claim)
    assert not review.check(answer, {})


def test_filter_and_reduction_on_same_column_need_their_own_offsets():
    text = "分子 fuel_kwh>=5 合计 fuel_kwh。分母合计 route_km。"
    test = dict(field="fuel_kwh", op="ge", values=[5])
    review, answer = study(text, term("fuel_kwh", test), term("route_km"))
    check = dict(kind="condition", slot="left.fuel_kwh", op="ge", values=[5], quote="fuel_kwh>=5")
    claim = measure("left", "fuel_kwh", start=text.rindex("fuel_kwh"))
    assert bind(review, answer, claim, check)
    assert not review.check(answer, {})
    with pytest.raises(agent.Repair):
        bind(review, answer, dict(claim, start=text.index("fuel_kwh")), check)
    with pytest.raises(agent.Repair):
        bind(review, answer, measure("left", "fuel_kwh"), check)


@pytest.mark.parametrize("definition,citation", [
    ("分子计数。只计 ticket_class=A 的记录。", "计数"),
    ("分子只计 ticket_class=A 的记录条数。", "分子只计 ticket_class=A 的记录条数"),
])
def test_count_and_component_qualification_can_be_cited_separately(definition, citation):
    text = definition + "分母合计 seats。"
    test = dict(field="ticket_class", op="eq", values=["A"])
    review, answer = study(text, term(None, test), term("seats"))
    use = condition("left", test)
    assert bind(review, answer, measure("left", citation), use, measure("right", "seats"))
    assert not review.check(answer, {})
    for bad in (measure("left", "ticket_class=A"), measure("left", "合计 seats")):
        with pytest.raises(agent.Repair):
            bind(review, answer, bad, use)


def test_component_use_without_source_arithmetic_does_not_create_a_count():
    text = "分子只计 ticket_class=A 的记录。分母合计 seats。"
    test = dict(field="ticket_class", op="eq", values=["A"])
    review, answer = study(text, term(None, test), term("seats"))
    assert not any(n.kind == "input" and n.slot == "left" for n in review.operative)
    assert bind(review, answer, condition("left", test), measure("right", "合计 seats"))
    with pytest.raises(agent.Repair):
        bind(review, answer, condition("left", test), measure("left", text))


def test_measure_locator_cannot_reintroduce_exempt_or_unscoped_inputs():
    for heading in ("分子", ""):
        text = f"{heading}合计 fuel_kwh。分母合计 route_km。"
        review, answer = study(text, term("fuel_kwh"), term("route_km"))
        if heading:
            review.exempt.update(n for n in review.operative if n.kind == "input" and n.slot == "left")
        with pytest.raises(agent.Repair):
            bind(review, answer, measure("left", "fuel_kwh"))

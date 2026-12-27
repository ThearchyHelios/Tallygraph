"""Predicate attachment across records, reductions and independent declarations."""
from types import SimpleNamespace

import pytest

from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, anchors, matches
from app.tally.host.learn_sources import Sources
from app.tally.tsm.knowledge import Proposal


def eq(field, value):
    return dict(field=field, op="eq", values=[value])


@pytest.fixture(params=[("station", "pass_type", "minutes", "tracks", "hub", "week"),
                        ("press", "edition", "words", "copies", "local", "paper")],
                ids=["bike_hire", "publishing"])
def item(request):
    group, category, value, other, one, two = request.param
    schema = {group: "TEXT", category: "TEXT", value: "INTEGER", other: "INTEGER", "key_id": "TEXT", "stamp": "DATE"}
    return SimpleNamespace(group=group, category=category, value=value, other=other,
                           a=f"{group}={one}", b=f"{category}={two}", tables={"T1": dict(columns=schema)},
                           A=eq(group, one), B=eq(category, two))


def inspect(item, text, *, population=(), left=(), right=None, value=None, basis=None):
    data = dict(object="volume", materials=text, tables=item.tables, zone="UTC")
    book = Sources(data)
    turn = SimpleNamespace(revision=1, uid="module", actor="local", incoming={})
    review = Review(book, Knowledge(data, turn, book))
    review.discover([])
    rule = dict(meaning="统计合计", quote=text, population=list(population),
                left=dict(op="sum", field=value or item.value, where=list(left)),
                right=dict(op="sum", field=item.other, where=list(right)) if right is not None else None)
    prop = Proposal(name="合计", unit="", axes={}, fact=dict(table="T1", day="stamp", keys=["key_id"]),
                    variants=[rule]).wire()
    review.check(dict(proposal=prop, locations=[[0, len(text)]]),
                 {slot: book.cite(quote) for slot, quote in (basis or {}).items()})
    return review, prop


@pytest.mark.parametrize("source", [
    "只纳入 {a} 的记录。对 {value} 求和。",
    "仅统计满足 {a} 的行，按 {value} 加总。",
    "对 {value} 求和。记录满足 {a} 才纳入统计。",
    "记录纳入条件：{a}。累计 {value}。",
    "记录资格：\n{a}。\n合计 {value}。",
    "在 {a} 的记录范围内对 {value} 求和。",
    "Only include rows where {a}. Sum {value}.",
])
def test_row_subject_is_bound_before_examining_the_only_input(item, source):
    t = item
    text = source.format(**vars(t))
    valid, prop = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    found, = [n for n in anchors(valid.book) if n.kind == "test" and not n.background]
    assert found.slot == "population." + t.group and valid.book.read(found.occurrence(valid.book)["ref"]) == t.a
    assert matches(found, prop, prop["variants"][0], valid.book, {})
    assert valid.claims[0]["conditions"][0]["slot"] == found.slot
    for invalid in (dict(left=[[t.A]]), dict(), dict(left=[[t.A]], population=[[t.A]]),
                    dict(population=[[t.A]], value=t.other)):
        assert inspect(t, text, **invalid)[0].gaps, (text, invalid)


@pytest.mark.parametrize("source", [
    "分子对 {b} 的 {value} 求和。",
    "分子是符合 {b} 的记录中 {value} 的总和。",
    "分子按 {b} 的 {value} 计算合计。",
    "分子 = 对 {b} 的 {value} 求和。",
    "分子只对 {b} 的记录求和 {value}。",
    "分子求和 {value}，条件为 {b}。",
])
def test_qualifier_of_the_summand_stays_local_to_the_numerator(item, source):
    t = item
    text = f"总体只计 {t.a}。" + source.format(**vars(t)) + f"分母合计 {t.other}。"
    yes = dict(population=[[t.A]], left=[[t.B]], right=[])
    valid, _ = inspect(t, text, **yes)
    assert not valid.gaps, valid.gaps
    assert [c["slot"] for c in valid.claims[0]["conditions"]] == ["population."+t.group, "left."+t.category]
    for invalid in (dict(population=[[t.A, t.B]], left=[]), dict(population=[], left=[[t.A, t.B]], right=[[t.A]]),
                    dict(population=[[t.B]], left=[[t.A]]), dict(left=[], right=[[t.B]]),
                    dict(basis={"left."+t.category: t.a}), dict(value=t.other)):
        assert inspect(t, text, **{**yes, **invalid})[0].gaps, (text, invalid)


@pytest.mark.parametrize("source", [
    "第一输入仅计 {a} 的记录，求和 {value}。",
    "分子仅纳入 {a} 的对象，按 {value} 加总。",
    "第一输入：\n只纳入 {a} 的记录。\n对 {value} 求和。",
])
def test_explicit_component_owns_its_qualified_records_even_if_alone(item, source):
    t = item
    text = source.format(**vars(t))
    valid, _ = inspect(t, text, left=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert inspect(t, text, population=[[t.A]])[0].gaps


def test_record_rule_and_input_rule_remain_independent_of_equal_effective_membership(item):
    t = item
    text = f"只纳入 {t.a} 的记录。第一输入对 {t.b} 的 {t.value} 求和。"
    valid, _ = inspect(t, text, population=[[t.A]], left=[[t.B]])
    assert not valid.gaps, valid.gaps
    for pop, where in (([[t.B]], [[t.A]]), ([[t.A, t.B]], []), ([], [[t.A, t.B]])):
        assert inspect(t, text, population=pop, left=where)[0].gaps


def test_a_record_filter_cannot_be_invented_as_a_single_reduction_filter(item):
    t = item
    text = f"仅纳入 {t.a} 的记录。合计 {t.value}。"
    bad, _ = inspect(t, text, left=[[t.A]])
    assert any(g["kind"] == "logic" and g["slot"] == "population." + t.group for g in bad.gaps)


def test_retired_qualification_does_not_bind_the_following_current_clause(item):
    t = item
    text = f"分母只计 {t.b}，已废止，现行规定只纳入 {t.a} 的记录。合计 {t.value}。"
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert any(r["force"] == "history" for r in valid.restricted)
    assert inspect(t, text, population=[[t.A, t.B]])[0].gaps
    assert inspect(t, text, population=[[t.A]], basis={"population."+t.group: t.b})[0].gaps


def test_sum_does_not_erase_a_real_dangling_connective_or_unknown_operand(item):
    t = item
    for phrase in (f"{t.a} 和", f"{t.a} 或 missing=extra", f"{t.a} 且 ({t.b}", f"{t.a} 且 {t.b} 或 {t.a}"):
        text = f"分子对 {phrase} 的 {t.value} 求和。"
        assert any(g["kind"] == "structure" for g in inspect(t, text, left=[[t.A]])[0].gaps)


def test_a_true_second_input_is_preserved_without_a_display_selector(item):
    t = item
    text = f"第一项合计 {t.value}。第二项对 {t.b} 的 {t.other} 求和。"
    valid, _ = inspect(t, text, right=[[t.B]])
    assert not valid.gaps
    assert valid.claims[0]["conditions"][0]["slot"] == "right." + t.category
    assert inspect(t, text)[0].gaps
    assert inspect(t, text, population=[[t.B]], right=[])[0].gaps


def test_reference_only_checks_cannot_supply_a_filter_or_invent_a_denominator(item):
    t = item
    text = (f"仅供参考的独立核查：第二项要求 {t.b} 且 {t.other} 非空。"
            f"现行只纳入 {t.a} 的记录。合计 {t.value}。")
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps
    assert len([r for r in valid.restricted if "condition" in r]) == 2
    assert inspect(t, text, population=[[t.A]], right=[])[0].gaps
    assert inspect(t, text, population=[[t.A]], left=[[t.B]])[0].gaps

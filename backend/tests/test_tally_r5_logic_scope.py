"""Predicate attachment across records, reductions and independent declarations."""
from types import SimpleNamespace

import pytest

from tests.tally_logic_samples import both, cite, distinguish, either
from tests.tally_scope_samples import (
    condition, difference, draft, eq, measured, pending, reject, requirement, unresolved, wrong_basis,
)


@pytest.fixture(params=[("station", "pass_type", "minutes", "tracks", "hub", "week"),
                        ("press", "edition", "words", "copies", "local", "paper")],
                ids=["bike_hire", "publishing"])
def item(request):
    group, category, value, other, one, two = request.param
    schema = {group: "TEXT", category: "TEXT", value: "INTEGER", other: "INTEGER", "key_id": "TEXT", "stamp": "DATE"}
    return SimpleNamespace(group=group, category=category, value=value, other=other,
                           a=f"{group}={one}", b=f"{category}={two}", tables={"T1": dict(columns=schema)},
                           A=eq(group, one), B=eq(category, two))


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
    valid = draft(t, text, condition(text, "population", t.A, t.a), population=[[t.A]])
    found, = [c for c in valid["grounding"]["claims"] if c["kind"] == "condition"]
    assert found["slot"] == "population." + t.group and found["quote"] == t.a
    measured(t, valid, population="01")
    for invalid in (dict(population=[], left=[[t.A]]), dict(population=[]), dict(left=[[t.A]]),
                    dict(value=t.other)):
        reject(t, valid, **invalid)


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
    valid = draft(t, text, condition(text, "population", t.A, t.a), condition(text, "left", t.B, t.b),
                  population=[[t.A]], left=[[t.B]], right=[])
    measured(t, valid, population="01", left="0", right="01")
    assert [c["slot"] for c in valid["grounding"]["claims"] if c["kind"] == "condition"] == [
        "population." + t.group, "left." + t.category]
    for invalid in (dict(population=[[t.A, t.B]], left=[]), dict(population=[], left=[[t.A, t.B]], right=[[t.A]]),
                    dict(population=[[t.B]], left=[[t.A]]), dict(left=[], right=[[t.B]]), dict(value=t.other)):
        reject(t, valid, **invalid)
    wrong_basis(t, valid, "left." + t.category, t.a)


@pytest.mark.parametrize("source", [
    "第一输入仅计 {a} 的记录，求和 {value}。",
    "分子仅纳入 {a} 的对象，按 {value} 加总。",
    "第一输入：\n只纳入 {a} 的记录。\n对 {value} 求和。",
])
def test_explicit_component_owns_its_qualified_records_even_if_alone(item, source):
    t = item
    text = source.format(**vars(t))
    valid = draft(t, text, condition(text, "left", t.A, t.a), left=[[t.A]])
    measured(t, valid, left="01")
    reject(t, valid, population=[[t.A]], left=[])


def test_record_rule_and_input_rule_remain_independent_of_equal_effective_membership(item):
    t = item
    text = f"只纳入 {t.a} 的记录。第一输入对 {t.b} 的 {t.value} 求和。"
    valid = draft(t, text, condition(text, "population", t.A, t.a), condition(text, "left", t.B, t.b),
                  population=[[t.A]], left=[[t.B]])
    expected = measured(t, valid, population="01", left="0")
    for pop, where, keys in (([[t.B]], [[t.A]], "02"), ([[t.A, t.B]], [], "0"), ([], [[t.A, t.B]], "0123")):
        reject(t, valid, population=pop, left=where)
        # A second draft without the original role claims has the same count, sum and members.
        # The structural comparison must still expose each changed role.
        other = draft(t, text, population=pop, left=where)
        assert measured(t, other, population=keys, left="0") == expected
        for path in ("variants[0].population", "variants[0].left"):
            distinguish(valid, other, path=path)


def test_a_record_filter_cannot_be_invented_as_a_single_reduction_filter(item):
    t = item
    text = f"仅纳入 {t.a} 的记录。合计 {t.value}。"
    valid = draft(t, text, condition(text, "population", t.A, t.a), population=[[t.A]])
    measured(t, valid, population="01")
    reject(t, valid, left=[[t.A]], population=[])
    moved = draft(t, text, condition(text, "left", t.A, t.a), left=[[t.A]])
    measured(t, moved, left="01")
    distinguish(valid, moved, path="variants[0].population")
    distinguish(valid, moved, path="grounding.claims")


def test_retired_qualification_does_not_bind_the_following_current_clause(item):
    t = item
    text = f"分母只计 {t.b}，已废止，现行规定只纳入 {t.a} 的记录。合计 {t.value}。"
    previous = f"分母只计 {t.b}，已废止"
    valid = draft(t, text, condition(text, "population", t.A, t.a), population=[[t.A]],
                  aside=[dict(quote=previous, reason="历史条款")])
    assert cite(text, [(0, previous), (text.index(t.a), t.a)]) == [previous, t.a]
    measured(t, valid, population="01")
    stale = difference(t, valid, "variants[0].population", population=[[t.A, t.B]])
    measured(t, stale, population="0")
    wrong_basis(t, valid, "population." + t.group, t.b)


def test_sum_does_not_erase_a_real_dangling_connective_or_unknown_operand(item):
    t = item
    phrases = (f"{t.a} 和", f"{t.a} 或 missing=extra", f"{t.a} 且 ({t.b}", f"{t.a} 且 {t.b} 或 {t.a}")
    invalid = (both(t.A, None), either(t.A, eq("missing", "extra")),
               both(t.A, {"all": [t.B, None]}), {"all": [t.A, t.B], "any": [t.A]})
    for phrase, malformed in zip(phrases, invalid, strict=True):
        text = f"分子对 {phrase} 的 {t.value} 求和。"
        state = draft(t, text, condition(text, "left", t.A, t.a), requirement(text, phrase),
                      left=[[t.A]], issues=[unresolved(phrase, "left")])
        pending(state, phrase)
        reject(t, state, left=malformed)
    # Two complete groupings of the last phrase give the same sum, but differ structurally.
    for grouping in (either(both(t.A, t.B), t.A), both(t.A, either(t.B, t.A))):
        alternative = difference(t, state, "variants[0].left", left=grouping)
        measured(t, alternative, left="01")
        pending(alternative, phrases[-1])


def test_a_true_second_input_is_preserved_without_a_display_selector(item):
    t = item
    text = f"第一项合计 {t.value}。第二项对 {t.b} 的 {t.other} 求和。"
    valid = draft(t, text, condition(text, "right", t.B, t.b), right=[[t.B]])
    measured(t, valid, right="02")
    assert valid["grounding"]["claims"][0]["slot"] == "right." + t.category
    reject(t, valid, right=None)
    reject(t, valid, population=[[t.B]], right=[])


def test_reference_only_checks_cannot_supply_a_filter_or_invent_a_denominator(item):
    t = item
    text = (f"仅供参考的独立核查：第二项要求 {t.b} 且 {t.other} 非空。"
            f"现行只纳入 {t.a} 的记录。合计 {t.value}。")
    reference = [t.b, t.other + " 非空"]
    valid = draft(t, text, condition(text, "population", t.A, t.a), population=[[t.A]],
                  aside=[dict(quote=q, reason="仅供参考") for q in reference])
    measured(t, valid, population="01")
    assert cite(text, [(text.index(q), q) for q in reference]) == reference
    added = difference(t, valid, "variants[0].right", right=[])
    measured(t, added, population="01", right="01")
    filtered = difference(t, valid, "variants[0].left", left=[[t.B]])
    measured(t, filtered, population="01", left="0")

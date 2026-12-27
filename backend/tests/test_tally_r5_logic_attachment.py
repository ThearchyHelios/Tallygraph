"""Attach each predicate to the source action and test both permitted and misplaced plans."""
from types import SimpleNamespace

import pytest

from app.tally.host.learn_review import anchors
from tests.test_tally_r5_logic_scope import eq, inspect


@pytest.fixture(params=[("grove", "variety", "kilos", "baskets", "east", "pear"),
                        ("gateway", "bundle", "octets", "seconds", "metro", "flex")],
                ids=["orchard", "telecom"])
def domain(request):
    x, y, amount, other, p, q = request.param
    columns = {x: "TEXT", y: "TEXT", amount: "INTEGER", other: "INTEGER", "stamp": "DATE", "key_id": "TEXT"}
    return SimpleNamespace(x=x, y=y, value=amount, other=other, a=f"{x}={p}", b=f"{y}={q}",
                           A=eq(x, p), B=eq(y, q), NA=dict(field=x, op="ne", values=[p]),
                           NB=dict(field=y, op="ne", values=[q]), null=dict(field=x, op="is_null", values=[]),
                           tables={"T1": dict(table="events", columns=columns)})


@pytest.mark.parametrize("source,spec", [
    ("加总 {value}，仅计入 {a} 的记录。", "A"),
    ("对 {value} 求和，排除满足 {a} 且 {b} 的记录。", "NA|NB"),
    ("累计 {value}，只纳入满足 {a} 或 {b} 的对象。", "A|B"),
    ("第一输入对 {value} 求和，排除 {a} 的记录。", "NA"),
])
def test_a_dependent_clause_qualifies_the_reduction_in_its_sentence(domain, source, spec):
    t = domain
    text = source.format(**vars(t))
    expression = [[getattr(t, code)] for code in spec.split("|")]
    valid, _ = inspect(t, text, left=expression)
    assert not valid.gaps, valid.gaps
    assert {r["slot"] for r in valid.claims[0]["conditions"]} == {"left." + row[0]["field"] for row in expression}
    for bad in [dict(population=expression), dict(), dict(left=expression, population=expression),
                dict(left=expression, value=t.other)]:
        assert inspect(t, text, **bad)[0].gaps, bad


@pytest.mark.parametrize("source", [
    "合计 {value}。只纳入 {a} 的记录。",
    "只纳入 {a} 的记录，合计 {value}。",
    "合计 {value}，总体只纳入 {a} 的记录。",
    "合计 {value}，记录资格为 {a}。",
    "对 {value} 求和，记录满足 {a} 才纳入统计。",
])
def test_an_independent_record_subject_or_heading_names_the_population(domain, source):
    t = domain
    text = source.format(**vars(t))
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert inspect(t, text, left=[[t.A]])[0].gaps


@pytest.mark.parametrize("source", [
    "总体排除满足 {a} 且 {b} 的记录，但 {x} 为空除外。",
    "总体排除 ({a} 且 {b})，但 {x} 为空的记录除外。",
    "总体排除 {a} 且 {b} 的记录，但 {x} 为空的记录计入。",
    "总体排除满足 {a} 且 {b} 的记录，但 {x} 为空的记录仍纳入。",
])
def test_exception_to_a_joint_exclusion_is_not_a_second_mandatory_test(domain, source):
    t = domain
    text = source.format(**vars(t)) + f"合计 {t.value}。"
    valid, _ = inspect(t, text, population=[[t.NB], [t.null], [t.NA]])
    assert not valid.gaps, valid.gaps
    conditions = valid.claims[0]["conditions"]
    assert [valid.book.read(r["ref"]) for r in conditions] == [t.a, t.b, t.x+" 为空"]
    for wrong in ([[t.NA], [t.NB]], [[t.NA, t.NB], [t.null]], [[t.NA, t.null], [t.NB, t.null]]):
        assert inspect(t, text, population=wrong)[0].gaps


def test_a_second_exclusion_cannot_reinstate_the_excluded_records(domain):
    t = domain
    text = f"总体排除满足 {t.a} 且 {t.b} 的记录，但 {t.x} 为空的记录也不计入。合计 {t.value}。"
    present = dict(field=t.x, op="present", values=[])
    valid, _ = inspect(t, text, population=[[t.NA, present], [t.NB, present]])
    assert not valid.gaps, valid.gaps
    assert inspect(t, text, population=[[t.NA], [t.NB], [t.null]])[0].gaps


@pytest.mark.parametrize("source", [
    "分子为总体的 {value} 之和，分母为总体的 {other} 之和。",
    "分子合计总体的 {value}，分母合计总体的 {other}。",
    "分子对总体的 {value} 求和，分母对全部记录的 {other} 求和。",
    "分子 = 总体的 {value} 之和，分母 = 全部记录的 {other} 之和。",
    "分子合计 {value}，分母合计 {other}。",
])
def test_the_population_as_projection_source_does_not_invent_a_filter(domain, source):
    t = domain
    text = f"总体限定 {t.a}。" + source.format(**vars(t))
    valid, _ = inspect(t, text, population=[[t.A]], right=[])
    assert not valid.gaps, valid.gaps
    assert [(n.slot, n.value) for n in anchors(valid.book) if n.kind == "input"] == [
        ("left", t.value), ("right", t.other)]
    assert [r["slot"] for r in valid.claims[0]["conditions"]] == ["population."+t.x]
    for bad in (dict(right=[[t.B]]), dict(left=[[t.A]]), dict(population=[]), dict(right=None), dict(value=t.other)):
        assert inspect(t, text, **{**dict(population=[[t.A]], right=[]), **bad})[0].gaps


def test_bare_projection_and_real_unlocated_filter_cannot_substitute_for_one_another(domain):
    t = domain
    text = f"总体的 {t.value} 之和，分母按全部记录合计 {t.other}。"
    valid, _ = inspect(t, text, right=[])
    assert not valid.gaps, valid.gaps
    assert inspect(t, text, right=[], population=[[t.A]])[0].gaps
    unresolved = f"总体只纳入合格记录的 {t.value} 之和，分母合计 {t.other}。"
    assert inspect(t, unresolved, right=[])[0].gaps
    assert inspect(t, unresolved, right=[], population=[[t.A]])[0].gaps
    assert inspect(t, f"分子 = {t.x}，合计 {t.value}。")[0].gaps

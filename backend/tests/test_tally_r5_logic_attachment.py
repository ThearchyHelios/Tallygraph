"""Attach each predicate to the source action and test both permitted and misplaced plans."""
from types import SimpleNamespace

import pytest

from tests.tally_logic_samples import both, compare, either, inverse
from tests.tally_scope_samples import (
    condition, difference, draft, eq, measured, pending, reject, requirement, unresolved,
)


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
    reference, expected = {
        "A": (t.A, "01"), "NA|NB": (inverse(both(t.A, t.B)), "123"),
        "A|B": (either(t.A, t.B), "012"), "NA": (inverse(t.A), "23"),
    }[spec]
    assert compare(t.tables["T1"]["columns"], reference, expression) == ["equal"]
    claims = [condition(text, "left", term, quote, branch=i, exception=term in (t.NA, t.NB))
              for i, ((term,), quote) in enumerate(zip(expression, (t.a, t.b)), 1)]
    valid = draft(t, text, *claims, left=expression)
    assert {r["slot"] for r in valid["grounding"]["claims"] if r["kind"] != "measure"} == {
        "left." + row[0]["field"] for row in expression}
    measured(t, valid, left=expected)
    for bad in [dict(population=expression, left=[]), dict(left=[]), dict(population=expression),
                dict(value=t.other)]:
        reject(t, valid, **bad)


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
    valid = draft(t, text, condition(text, "population", t.A, t.a), population=[[t.A]])
    measured(t, valid, population="01")
    reject(t, valid, population=[], left=[[t.A]])


@pytest.mark.parametrize("source", [
    "总体排除满足 {a} 且 {b} 的记录，但 {x} 为空除外。",
    "总体排除 ({a} 且 {b})，但 {x} 为空的记录除外。",
    "总体排除 {a} 且 {b} 的记录，但 {x} 为空的记录计入。",
    "总体排除满足 {a} 且 {b} 的记录，但 {x} 为空的记录仍纳入。",
])
def test_exception_to_a_joint_exclusion_is_not_a_second_mandatory_test(domain, source):
    t = domain
    text = source.format(**vars(t)) + f"合计 {t.value}。"
    population = [[t.NB], [t.null], [t.NA]]
    valid = draft(t, text, condition(text, "population", t.NA, t.a, branch=3, exception=True),
                  condition(text, "population", t.NB, t.b, branch=1, exception=True),
                  condition(text, "population", t.null, t.x + " 为空", branch=2, exception=True),
                  population=population)
    assert [c["quote"] for c in valid["grounding"]["claims"] if c["kind"] == "exception"] == [
        t.a, t.b, t.x + " 为空"]
    measured(t, valid, population="12345", extra=[(None, t.B["values"][0]), (None, "other")])
    source_tree = either(inverse(both(t.A, t.B)), t.null)
    for wrong in ([[t.NA], [t.NB]], [[t.NA, t.NB], [t.null]], [[t.NA, t.null], [t.NB, t.null]]):
        good, bad = compare(t.tables["T1"]["columns"], source_tree, population, wrong)
        assert good == "equal" and bad == "narrower"
        reject(t, valid, population=wrong)


def test_a_second_exclusion_cannot_reinstate_the_excluded_records(domain):
    t = domain
    text = f"总体排除满足 {t.a} 且 {t.b} 的记录，但 {t.x} 为空的记录也不计入。合计 {t.value}。"
    present = dict(field=t.x, op="present", values=[])
    population, wrong = [[t.NA, present], [t.NB, present]], [[t.NA], [t.NB], [t.null]]
    valid = draft(t, text, condition(text, "population", t.NA, t.a, exception=True),
                  condition(text, "population", t.NB, t.b, branch=2, exception=True),
                  condition(text, "population", present, t.x + " 为空", exception=True, branch=None),
                  population=population)
    measured(t, valid, population="123", extra=[(None, t.B["values"][0]), (None, "other")])
    assert compare(t.tables["T1"]["columns"], both(inverse(both(t.A, t.B)), inverse(t.null)),
                   population, wrong) == ["equal", "wider"]
    reject(t, valid, population=wrong)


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
    valid = draft(t, text, condition(text, "population", t.A, t.a), population=[[t.A]], right=[])
    measured(t, valid, population="01", right="01")
    claims = valid["grounding"]["claims"]
    assert [(c["slot"], c["field"]) for c in claims if c["kind"] == "measure"] == [
        ("left", t.value), ("right", t.other)]
    assert [c["slot"] for c in claims if c["kind"] == "condition"] == ["population." + t.x]
    invented = difference(t, valid, "variants[0].right", right=[[t.B]])
    measured(t, invented, population="01", right="0")
    for bad in (dict(left=[[t.A]]), dict(population=[]), dict(right=None), dict(value=t.other)):
        reject(t, valid, **bad)


def test_bare_projection_and_real_unlocated_filter_cannot_substitute_for_one_another(domain):
    t = domain
    text = f"总体的 {t.value} 之和，分母按全部记录合计 {t.other}。"
    valid = draft(t, text, right=[])
    measured(t, valid, right="0123")
    invented = difference(t, valid, "variants[0].population", population=[[t.A]])
    measured(t, invented, population="01", right="01")

    source = f"总体只纳入合格记录的 {t.value} 之和，分母合计 {t.other}。"
    missing = "合格记录"
    unknown = draft(t, source, requirement(source, missing), right=[], issues=[unresolved(missing)])
    pending(unknown, missing)
    pending(difference(t, unknown, "variants[0].population", population=[[t.A]]), missing)
    reject(t, unknown, basis={"population." + t.x: t.a})

    source = f"分子 = {t.x}，合计 {t.value}。"
    ambiguous = draft(t, source, requirement(source, t.x, field=t.x), issues=[unresolved(t.x, "left")])
    pending(ambiguous, t.x)
    reject(t, ambiguous, value=t.x)

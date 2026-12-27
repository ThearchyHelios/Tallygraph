"""The check, the checked key and a retirement all retain their own source scope."""
import pytest

from app.tally.host.learn_sources import Sources
from tests.test_tally_r5_logic_attachment import domain  # noqa: F401
from tests.test_tally_r5_logic_scope import inspect


def authority(book, excerpt):
    return book.authority(*book.cite(excerpt)[:2])


@pytest.mark.parametrize("prior,notice", [
    ("总体仅纳入 {a}", "已废止"),
    ("总体排除 {a}，且排除 {b}", "上述规定已被撤销"),
    ("总体仅纳入 {a}，且 {b}", "该规定已经废止"),
    ("总体排除 {a} 的记录，但 {x} 为空除外", "该限制已作废"),
])
def test_retirement_follows_the_single_governing_subject_and_its_dependents(domain, prior, notice):
    t = domain
    old = prior.format(**vars(t))
    live = f"现行总体仅纳入 {t.y} 非空的记录"
    text = f"{old}。{notice}。{live}。合计 {t.value}。"
    required = dict(field=t.y, op="present", values=[])
    valid, _ = inspect(t, text, population=[[required]])
    assert not valid.gaps, valid.gaps
    status = authority(valid.book, old)
    assert status["currency"] == "retired" and not status["active"]
    assert notice in [valid.book.read(r) for r in authority(valid.book, t.a)["basis"]]
    assert authority(valid.book, live)["active"]
    assert [r["slot"] for r in valid.claims[0]["conditions"]] == ["population."+t.y]
    assert inspect(t, text, population=[[t.A, required]])[0].gaps


@pytest.mark.parametrize("boundary", ["，", "。"])
def test_a_new_explicit_subject_breaks_the_retirement_dependency(domain, boundary):
    t = domain
    active = f"总体仅纳入 {t.a}"
    old = f"且分子只计 {t.b}"
    text = f"{active}{boundary}{old}。该规定已经废止。合计 {t.value}。"
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert authority(valid.book, active)["active"]
    assert not authority(valid.book, old)["active"]
    assert inspect(t, text)[0].gaps


@pytest.mark.parametrize("aside", ["已废止？", "上述规定并未废止。", "其他条款已作废。", "“已废止”是备注。", "“运费限制”已废止。"])
def test_quoted_unrelated_negative_or_uncertain_notices_cannot_waive_a_rule(domain, aside):
    t = domain
    clause = f"总体仅纳入 {t.a}"
    text = f"{clause}。{aside}合计 {t.value}。"
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert authority(valid.book, clause)["active"]
    assert inspect(t, text)[0].gaps


def test_coordination_without_a_dependent_predicate_does_not_extend_a_waiver(domain):
    t = domain
    live = f"总体仅纳入 {t.a}"
    text = f"{live}，且 {t.y} 另有归档说明。该说明已废止。合计 {t.value}。"
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert authority(valid.book, live)["active"]
    assert inspect(t, text)[0].gaps


@pytest.mark.parametrize("obligation,subject,kind", [
    ("独立核查 T1 总体的 key_id 列必须非空", "key_id", "required"),
    ("独立核查 T1 的 key_id，必须非空", "key_id", "required"),
    ("独立核查 T1 的 key_id，key_id 必须非空", "key_id", "required"),
    ("单独核查 T1 的 {y} 列，必须同时包含 S4 和 S7", "{y}", "contains"),
    ("独立核查 T1 总体的 {y} 列必须同时包含 S4 和 S7", "{y}", "contains"),
])
def test_an_independent_check_has_one_verifiable_object_and_no_row_predicate(domain, obligation, subject, kind):
    t = domain
    notice = obligation.format(**vars(t))
    field = subject.format(**vars(t))
    live = f"总体限定 {t.a}"
    text = f"{notice}，{live}。合计 {t.value}。"
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert authority(valid.book, notice)["purpose"] == "domain"
    assert authority(valid.book, live)["active"]
    check, = valid.book.domain_checks()
    assert (check["kind"], check["tables"], check["field"]) == (kind, ["T1"], field)
    assert check["values"] == (["S4", "S7"] if kind == "contains" else [])
    assert "，".join(sorted((valid.book.read(r) for r in check["basis"]), key=notice.index)) == notice
    assert [r["slot"] for r in valid.claims[0]["conditions"]] == ["population."+t.x]
    forged = dict(field=field, op="present", values=[])
    assert inspect(t, text, population=[[t.A, forged]])[0].gaps
    assert inspect(t, text, population=[[t.A]], left=[[forged]])[0].gaps


def test_distinct_obligations_are_not_collapsed_or_waived_by_an_adjacent_check(domain):
    t = domain
    book = Sources(dict(materials=f"独立核查 T1 的 {t.x} 列必须非空，{t.y} 的码域须单独核查。"
                                  f"总体只纳入 {t.y} 非空的记录。", tables=t.tables))
    assert [(r["field"], r["kind"]) for r in book.domain_checks()] == [(t.x, "required"), (t.y, "unresolved")]
    assert authority(book, f"总体只纳入 {t.y} 非空的记录")["active"]


def test_a_matching_column_name_on_another_table_cannot_fill_a_missing_check(domain):
    t = domain
    tables = dict(t.tables, T2=dict(table="register", columns=t.tables["T1"]["columns"]))
    book = Sources(dict(materials=f"独立核查 T1 的 {t.x}，T2 的 {t.x} 必须非空。", tables=tables))
    assert [(r["tables"], r["kind"]) for r in book.domain_checks()] == [
        (["T1"], "unresolved"), (["T2"], "required")]


def test_a_retired_check_cannot_leave_its_subject_as_a_pending_obligation(domain):
    t = domain
    live = f"总体仅计 {t.a}"
    notice = "独立核查 T1 的 key_id，必须非空"
    text = f"{live}，{notice}。该要求已被撤销。合计 {t.value}。"
    valid, _ = inspect(t, text, population=[[t.A]])
    assert not valid.gaps, valid.gaps
    assert authority(valid.book, notice)["currency"] == "retired"
    assert not valid.book.domain_checks()
    assert authority(valid.book, live)["active"]
    assert inspect(t, text)[0].gaps


def test_a_check_does_not_absorb_a_separate_membership_or_its_null_requirement(domain):
    t = domain
    text = f"独立核查 T1 的 key_id 必须非空，总体只纳入 {t.a}，且 {t.y} 非空。合计 {t.value}。"
    required = dict(field=t.y, op="present", values=[])
    valid, _ = inspect(t, text, population=[[t.A, required]])
    assert not valid.gaps, valid.gaps
    assert len(valid.book.domain_checks()) == 1
    assert inspect(t, text, population=[[t.A]])[0].gaps
    assert inspect(t, text, population=[[t.A]], left=[[required]])[0].gaps

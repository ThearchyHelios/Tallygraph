"""The check, the checked key and a retirement all retain their own source scope."""
import pytest

from app.tally.host import active_learning, learn_coverage, learn_inventory, learn_reextract, learning_checks
from app.tally.host.learn_protocol import Grounding
from app.tally.tsm import predicates
from tests.tally_logic_samples import cite, compare, unsigned
from tests.tally_scope_samples import (
    condition, difference, draft, measured, reject, requirement, unresolved, wrong_basis,
)
from tests.test_tally_r5_logic_attachment import domain  # noqa: F401


def current(t, text, active, *background):
    """Proposed boundaries are explicit annotations. No notice is itself an authorization."""
    valid = draft(t, text, condition(text, "population", t.A, t.a), population=[[t.A]],
                  aside=[dict(quote=q, reason="另行核对") for q in background])
    spans = [active, *background]
    assert cite(text, [(text.index(q), q) for q in spans]) == spans
    measured(t, valid, population="01")
    reject(t, valid, population=[])
    return valid


def profile(field, values):
    items = [dict(row={field: v}) for v in values]
    return learning_checks._profile(items, {field: predicates.domain("TEXT")})[field]


def separate_checks(tables, text, required, missing, *conditions):
    """No measure was supplied for these fragments. Keep the pending question without a rule."""
    state = dict(object="volume", zone="UTC", materials=text,
                 tables={k: dict(tab, column_order=list(tab["columns"])) for k, tab in tables.items()})
    references = [required, missing, *conditions]
    assert cite(text, [(r["start"], r["quote"]) for r in references]) == [r["quote"] for r in references]
    issue = unresolved(missing["quote"])
    state.update(active_learning.candidate(state, dict(question=issue["question"], issues=[issue])))
    assert state["notices"] == [issue] and "proposal" not in state
    unsigned(state)

    def normalized(refs):
        data = Grounding.model_validate(dict(version=1, claims=refs)).wire()
        return learn_reextract._claims(data, text)

    complete = normalized(references)
    assert {(r["table"], r["field"], r.get("op")) for r in complete if r["kind"] == "requirement"} == {
        (required["table"], required["field"], "present"), (missing["table"], missing["field"], None)}
    for collapsed in ([required, *conditions], [missing, *conditions],
                      [required, dict(missing, op="present", values=[]), *conditions]):
        assert normalized(collapsed) != complete

    # Columns with equal names have separate source versions and ordinal coordinates.
    inputs = learn_inventory._inputs("synthetic", state)
    units = learn_coverage.inventory(**inputs)["units"]
    index = {(u["source_id"], u["position"]["name"]): u for u in units if u["kind"] == "catalog"}
    first, second = [index[r["table"], r["field"]] for r in (required, missing)]
    assert first["id"] != second["id"]
    citation = dict(item_id="column", unit_id=first["id"], source_id=first["source_id"],
                    version=first["version"], position=first["position"],
                    value=dict(name=required["field"], type="TEXT"))
    report = learn_coverage.check(**inputs, citations=[citation])
    assert report["matched"] == [dict(item_id="column", unit_id=first["id"])]
    assert second["id"] in report["missing"] and report["semantic_coverage"] == "unknown"
    wrong = learn_coverage.check(**inputs, citations=[dict(citation, unit_id=second["id"])])
    error = "source_changed" if first["source_id"] != second["source_id"] else "wrong_position"
    assert wrong["rejected"] == [dict(index=0, reason=error)]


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
    valid = draft(t, text, condition(text, "population", required, live), population=[[required]],
                  aside=[dict(quote=old, reason="原条款"), dict(quote=notice, reason="退役说明")])
    assert cite(text, [(0, old), (text.index(notice), notice), (text.index(live), live)]) == [old, notice, live]
    assert [r["slot"] for r in valid["grounding"]["claims"] if r["kind"] == "condition"] == [
        "population." + t.y]
    measured(t, valid, extra=[(t.A["values"][0], None), ("other", None)])
    stale = difference(t, valid, "variants[0].population", population=[[t.A, required]])
    measured(t, stale, population="01", extra=[(t.A["values"][0], None), ("other", None)])
    wrong_basis(t, valid, "population." + t.y, old)


@pytest.mark.parametrize("boundary", ["，", "。"])
def test_a_new_explicit_subject_breaks_the_retirement_dependency(domain, boundary):
    t = domain
    active = f"总体仅纳入 {t.a}"
    old = f"且分子只计 {t.b}"
    notice = "该规定已经废止"
    text = f"{active}{boundary}{old}。{notice}。合计 {t.value}。"
    valid = current(t, text, active, old, notice)
    stale = difference(t, valid, "variants[0].left", left=[[t.B]])
    measured(t, stale, population="01", left="0")
    wrong_basis(t, valid, "population." + t.x, old)


@pytest.mark.parametrize("aside", ["已废止？", "上述规定并未废止。", "其他条款已作废。", "“已废止”是备注。", "“运费限制”已废止。"])
def test_quoted_unrelated_negative_or_uncertain_notices_cannot_waive_a_rule(domain, aside):
    t = domain
    clause = f"总体仅纳入 {t.a}"
    text = f"{clause}。{aside}合计 {t.value}。"
    valid = current(t, text, clause, aside)
    wrong_basis(t, valid, "population." + t.x, aside)


def test_coordination_without_a_dependent_predicate_does_not_extend_a_waiver(domain):
    t = domain
    live = f"总体仅纳入 {t.a}"
    note = f"且 {t.y} 另有归档说明"
    text = f"{live}，{note}。该说明已废止。合计 {t.value}。"
    valid = current(t, text, live, note, "该说明已废止")
    wrong_basis(t, valid, "population." + t.x, note)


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
    # A whole-column requirement for both members is distinct from a per-row IN test.
    op, values = ("contains", ["S4", "S7"]) if kind == "contains" else ("present", [])
    check = requirement(text, notice, field=field, op=op, values=values)
    valid = draft(t, text, check, condition(text, "population", t.A, t.a), population=[[t.A]])
    refs = valid["grounding"]["claims"]
    bound, = [r for r in refs if r["kind"] == "requirement"]
    assert (bound["table"], bound["field"], bound["op"], bound["values"]) == ("T1", field, op, values)
    assert (bound["start"], bound["quote"]) == (0, notice)
    assert [r["slot"] for r in refs if r["kind"] == "condition"] == ["population." + t.x]
    measured(t, valid, population="01")
    difference(t, valid, "grounding.claims", claims=refs[1:])
    # The last two rows are outside the population. Whole-column observations must include them.
    if kind == "contains":
        rows = ["S4", "S4", "S7", "S9"]
        frequencies = dict(profile(field, rows)["common"])
        assert frequencies == {"S4": 2, "S7": 1, "S9": 1}
        assert set(bound["values"]) <= frequencies.keys()
        assert not set(values) <= dict(profile(field, rows[:2])["common"]).keys()
        difference(t, valid, "variants[0].population", population=[[t.A, dict(field=field, op="in", values=values)]])
        for omitted in values:
            without = profile(field, [v for v in rows if v != omitted])
            assert set(values) - dict(without["common"]).keys() == {omitted}
            partial = dict(check, values=[v for v in values if v != omitted])
            difference(t, valid, "grounding.claims", claims=[partial, *refs[1:]])
    else:
        rows = ["0", "1", "2", "3"]
        assert profile(field, rows)["nulls"] == 0
        assert profile(field, rows[:2])["nulls"] == 0
        assert profile(field, [*rows[:3], None])["nulls"] == 1
    forged = dict(field=field, op="present", values=[])
    difference(t, valid, "variants[0].population", population=[[t.A, forged]])
    difference(t, valid, "variants[0].left", left=[[forged]])


def test_distinct_obligations_are_not_collapsed_or_waived_by_an_adjacent_check(domain):
    t = domain
    first = f"独立核查 T1 的 {t.x} 列必须非空"
    second = f"{t.y} 的码域须单独核查"
    live = f"总体只纳入 {t.y} 非空的记录"
    text = f"{first}，{second}。{live}。"
    present = dict(field=t.y, op="present", values=[])
    separate_checks(t.tables, text, requirement(text, first, field=t.x, op="present", values=[]),
                    requirement(text, second, field=t.y), condition(text, "population", present, live))
    assert compare(t.tables["T1"]["columns"], present, [[present]], []) == ["equal", "wider"]
    assert profile(t.x, ["one", None])["nulls"] == 1 and profile(t.y, ["one", "two"])["nulls"] == 0


def test_a_matching_column_name_on_another_table_cannot_fill_a_missing_check(domain):
    t = domain
    tables = dict(t.tables, T2=dict(table="register", columns=t.tables["T1"]["columns"]))
    first, second = f"独立核查 T1 的 {t.x}", f"T2 的 {t.x} 必须非空"
    text = f"{first}，{second}。"
    separate_checks(tables, text, requirement(text, second, field=t.x, table="T2", op="present", values=[]),
                    requirement(text, first, field=t.x, table="T1"))
    observed = {"T1": ["one", None], "T2": ["one", "two"]}
    assert {tag: profile(t.x, rows)["nulls"] for tag, rows in observed.items()} == {"T1": 1, "T2": 0}


def test_a_retired_check_cannot_leave_its_subject_as_a_pending_obligation(domain):
    t = domain
    live = f"总体仅计 {t.a}"
    notice = "独立核查 T1 的 key_id，必须非空"
    text = f"{live}，{notice}。该要求已被撤销。合计 {t.value}。"
    valid = current(t, text, live, notice, "该要求已被撤销")
    claims = valid["grounding"]["claims"]
    assert not valid["notices"] and not [c for c in claims if c["kind"] == "requirement"]
    retired = requirement(text, notice, field="key_id", op="present", values=[])
    difference(t, valid, "grounding.claims", claims=[retired, *claims])


def test_a_check_does_not_absorb_a_separate_membership_or_its_null_requirement(domain):
    t = domain
    notice = "独立核查 T1 的 key_id 必须非空"
    text = f"{notice}，总体只纳入 {t.a}，且 {t.y} 非空。合计 {t.value}。"
    required = dict(field=t.y, op="present", values=[])
    valid = draft(t, text, requirement(text, notice, field="key_id", op="present", values=[]),
                  condition(text, "population", t.A, t.a), condition(text, "population", required, t.y + " 非空"),
                  population=[[t.A, required]])
    check, = [c for c in valid["grounding"]["claims"] if c["kind"] == "requirement"]
    assert check["table"] == "T1" and check["field"] == "key_id"
    measured(t, valid, population="01", extra=[(t.A["values"][0], None)])
    assert profile("key_id", ["0", "1", "2", None, "4"])["nulls"] == 1
    reject(t, valid, population=[[t.A]])
    reject(t, valid, population=[[t.A]], left=[[required]])

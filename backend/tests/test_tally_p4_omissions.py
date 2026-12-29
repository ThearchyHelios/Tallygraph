"""Unsigned omission checks on local material. No login, grant or model."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.tally.contracts import Period, Refusal, digest
from app.tally.host import learn_dispositions as dispositions, learn_inventory, learn_omissions as checks, trials
from app.tally.tse import qualified
from tests.test_tally_m1_windows import inputs, full_clock, DAY


WINDOW = Period(start=DAY["start"], end=DAY["end"])


def data():
    d, raw = inputs()
    _, _, members = qualified.qualify(d, raw, full_clock(d))
    return d, raw["base"], members


def test_each_new_observed_value_reopens_the_domain_even_if_totals_are_equal():
    d, base, members = data()
    ids = set()
    for value in ("1", 1, True, False, None, "new"):
        base[0]["row"]["extra"] = value
        result = checks.census(d, base, WINDOW, members, ["extra"])
        assert result["complete"]
        bucket, = result["groups"]
        assert bucket["count"] == 1 and bucket["disposition"] == "irrelevant"
        ids.add(digest(result))
    assert len(ids) == 6


def test_catalog_and_user_supplied_state_columns_never_grant_field_access():
    state = {"tables": {"A": {"columns": {"s": "INT", "n": "INT"}, "status_fields": ["s"]}},
             "proposal": {"fact": {"table": "A"}}}
    assert checks.fields(state, ["n"]) == ["n", "s"]
    for fields in (["hidden"], ["n", "n"]):
        with pytest.raises(Refusal, match="状态列"):
            checks.fields(state, fields)


def test_no_sample_or_truncated_set_can_replace_a_complete_domain(monkeypatch):
    d, base, members = data()
    assert not checks.census(d, base, WINDOW, members, ["unknown"])["complete"]
    assert checks.census(d, base + base, WINDOW, members, ["x"])["reason"] == "identity_gap"
    assert checks.census(d, base, WINDOW, {}, ["x"])["reason"] == "identity_gap"
    monkeypatch.setattr(checks, "_MAX_BUCKETS", 0)
    assert checks.census(d, base, WINDOW, members, ["x"])["reason"] == "domain_limit"


def test_census_uses_unscreened_rows_and_retains_mixed_treatment():
    d, base, members = data()
    from app.tally.tsm.knowledge import Test
    d.program.rule.population = [[Test(field="x", op="eq", values=[3])]]
    second = deepcopy(base[0])
    second["row"]["key"] = "second"
    members[(next(iter(members))[0], "second")] = {"population": False}
    census = checks.census(d, base + [second], WINDOW, members, [])
    assert census["fields"] == ["x"]
    assert {(g["value"], g["disposition"]) for g in census["groups"]} == {("3", "included"), ("3", "excluded")}


def reference(**changes):
    return {**dict(source="local", version="1", position="C6", period=WINDOW.wire(), unit="U", value="2/3"),
            **changes}


def test_existing_number_only_opens_a_local_investigation():
    trial = {"binding": "t", "feedback": {"period": WINDOW.wire(), "results": [
        {"value": "2/3"}, {"value": "1"}, {"issue": {"code": "gap"}}]}}
    saved = deepcopy(trial)
    result = checks.discrepancy(reference(), trial, "U")
    issue, = result["investigations"]
    assert result["status"] == "different" and result["unmeasured"] == [2]
    assert (issue["status"], issue["candidate"], issue["difference"]) == ("open", 1, "1/3")
    assert checks.discrepancy(reference(), trial, "%")["status"] == "incomparable"
    assert checks.discrepancy(reference(period=dict(start="2024-01-01", end="2024-01-02")), trial, "U")["status"] == "incomparable"
    assert trial == saved and checks.discrepancy(None, trial, "U") is None
    trial["feedback"]["results"] = [{"value": "2/3"}]
    assert checks.discrepancy(reference(), trial, "U")["status"] == "matched"
    trial["feedback"]["results"] = []
    assert checks.discrepancy(reference(), trial, "U")["status"] == "unknown"
    assert "investigations" not in trials.model_feedback(saved, share=True)


@pytest.mark.parametrize("change", [{"value": "nan"}, {"value": "0/0"}, {"position": " "}, {"source": ""}])
def test_unresolvable_report_has_no_implicit_zero(change):
    with pytest.raises(ValidationError):
        checks.Reference.model_validate(reference(**change))


def test_distinct_repeated_paragraph_positions_and_answers_need_disposition():
    state = {"materials": "a\r\nb\na", "tables": {}, "object": "x", "zone": "UTC",
             "answers": [{"action": "a", "response": "a"}]}
    learn_inventory.pin("t", state)
    rows = dispositions.paragraphs("t", state)
    assert [r["text"] for r in rows] == ["a", "b", "a", "a"] and len(set(r["id"] for r in rows)) == 4
    state["materials"] = "a\na"
    with pytest.raises(Refusal) as err:
        dispositions.paragraphs("t", state)
    assert err.value.code == "inventory_changed"


@pytest.mark.parametrize("change,code", [
    ({"paragraphs": []}, "paragraph_pending"),
    ({"paragraphs": [dict(id="second", action="outside", basis="different")]}, "paragraph_pending"),
    ({"differences": []}, "extraction_pending"), ({"differences": ["d", "d"]}, "extraction_pending"),
    ({"domain": "other"}, "omission_review"), ({"version": "old"}, "omission_review"),
])
def test_unresolved_or_stale_review_rejected_without_signing(change, code):
    check = dict(missing=[], version="v", domain="c", period=WINDOW.wire(),
                 paragraphs=[{"id": "p"}], differences=[{"id": "d"}])
    draft = dict(version="v", domain="c", paragraphs=[dict(id="p", action="used", basis="x")], differences=["d"])
    with pytest.raises(Refusal) as err:
        dispositions.validate(check, dispositions.Review.model_validate({**draft, **change}), WINDOW.wire())
    assert err.value.code == code


def test_blank_exclusion_reason_fails_before_review():
    with pytest.raises(ValidationError):
        dispositions.Disposition(id="p", action="outside", basis=" ")

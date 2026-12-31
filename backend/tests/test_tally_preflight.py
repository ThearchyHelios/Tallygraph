"""Exercise the actual, stateless learning preflight. No accounts or registered state."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.api import tally
from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning, learning
from app.tally.host import learn_preflight as pf


def run(**fields):
    request = pf.Request(version=pf.VERSION, **fields)
    before = deepcopy(request.model_dump())
    normal = pf.inspect(request)
    disabled = pf.inspect(request, disable_hints=True)
    assert before == request.model_dump()
    assert disabled["controls"] == dict(hints_enabled=False, hints_used=False)
    assert normal == dict(disabled, controls=dict(hints_enabled=True, hints_used=False))
    assert normal["qualifications"] == {"submit": None, "publish": None}
    assert normal["usage"] == dict(model_requests=0, source_reads=0, writes=0)
    assert [event["sequence"] for event in normal["events"]] == list(range(len(normal["events"])))
    return normal


def stage(result, name):
    return next(e for e in result["events"] if e["stage"] == name)


def test_no_supplied_actor_statement_or_grade_can_change_qualification():
    assert any(r.path == "/api/tally/learning/preflight" for r in tally.router.routes)
    blank = run()
    for key in ("request", "evidence", "decisions"):
        asserted = run(**{key: dict(ready=True, approved=True, level="L3")})
        assert asserted["events"] == blank["events"]
        assert asserted["request_hash"] != blank["request_hash"]
    assert not any(e["status"] in ("satisfied", "conflict") for e in blank["events"])
    with pytest.raises(ValidationError):
        pf.Request(version=pf.VERSION, verified=True)


def test_first_intrinsic_conflict_survives_unverified_sources():
    dup = {"source_id": "s", "table": "t"}
    result = run(zone="Invalid/Zone", period=dict(start="2026-03-02", end="2026-03-01"),
                 sources=[dup, dup], evidence="cannot resolve externally")
    assert result["first_conflict"] == stage(result, "zone")
    assert stage(result, "period")["status"] == "conflict"
    assert stage(result, "sources")["code"] == "duplicate_table"
    assert stage(result, "identity")["status"] == "unknown"
    assert stage(result, "trial")["status"] == "not_reached"


def test_ordinary_begin_shares_the_pre_read_checks_and_original_offsets():
    ref = dict(source_id="id", table="t")
    text = "   12345\r\n  "
    body = learning.Begin(materials=text, sources=[ref], zone="UTC",
                          consent={"provider": "local", "destination": "no-dispatch"})
    assert body.materials == text
    assert pf.start(body).zone == "UTC"
    body.sources *= 2
    with pytest.raises(Refusal) as error:
        pf.start(body)
    assert error.value.code == stage(run(sources=[ref, ref]), "sources")["code"]


@pytest.mark.parametrize("bad", [False, "0", None, 0.0, 2])
def test_cell_is_not_replaced_by_a_coercible_value(bad):
    src = dict(kind="cells", source_id="book", version="v", table="t", shape=[1, 1],
               columns=["n"], rows=[[0]], complete=True)
    target = dict(source_id="book", version="v", position=dict(row=0, column=0, table="t", name="n"))
    linked = run(originals=[src], citations=[dict(target, value=0)])
    broken = run(originals=[src], citations=[dict(target, value=bad)])
    assert stage(linked, "citations")["code"] == "literal_match"
    assert broken["first_conflict"]["code"] == "wrong_value"
    assert stage(linked, "inventory") == stage(broken, "inventory")
    assert linked["request_hash"] != broken["request_hash"]


def test_literal_codepoints_are_distinct_from_rule_coverage():
    text = "  😃a\r\n😃a."
    ref = dict(source_id="original", version=digest(text), position=dict(start=6, end=8), value="😃a")
    out = run(materials=text, citations=[ref])
    assert stage(out, "citations")["code"] == "literal_part"
    assert stage(out, "inventory")["units"] == 2
    assert stage(out, "registration")["status"] == "unknown"
    assert stage(run(materials=text, citations=[dict(ref, version="wrong")]), "citations")["status"] == "unknown"
    assert stage(run(materials=text, citations=[dict(ref, value="ab")]), "citations")["status"] == "conflict"


def test_structural_proposal_uses_the_production_decoder_but_cannot_issue_a_credential():
    fields = [dict(name=name, type=kind) for name, kind in (("d", "DATE"), ("k", "TEXT"), ("n", "INTEGER"))]
    source = dict(kind="catalog", source_id="T1", table="a", columns=fields, version="1",
                  shape=[len(fields)], complete=True)
    proposal = dict(name="Total", unit="", axes={}, fact=dict(table="T1", day="d", keys=["k"]),
                    roster=None, variants=[dict(meaning="Total", quote="Total", left=dict(op="sum", field="n"))])
    out = run(materials="Total", originals=[source], proposal=proposal)
    assert stage(out, "proposal")["code"] == "structural_only"
    assert stage(out, "source_authority")["status"] == "unknown"
    proposal["variants"][0]["left"]["field"] = "neither"
    assert stage(run(materials="Total", originals=[source], proposal=proposal), "proposal")["status"] == "unknown"
    assert active_learning.hints_enabled()

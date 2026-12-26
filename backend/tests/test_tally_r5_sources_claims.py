"""Contract controls at the review-to-ledger boundary."""
from types import SimpleNamespace

from app.tally.contracts import digest
from app.tally.host.learn_claim_evidence import bind_claims
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, effects
from app.tally.host.learn_sources import Sources


def test_a_correction_binds_its_own_location_without_using_an_old_or_adjacent_operand():
    data = dict(object="clinic", materials="分子仅计 grade>=7。分子仅计 grade>=9。分子仅计 grade>=6。",
                tables={"Q": dict(table="visits", columns=dict(grade="INTEGER", tag="TEXT", day="DATE"))})
    book = Sources(data)
    memory = Knowledge(data, SimpleNamespace(uid="visit", actor="clerk", incoming={}, revision=1), book)
    review = Review(book, memory)
    old, fixed, other = (n for n in review.needs if n.kind == "test")
    term = dict(op="count", where=[[dict(field="grade", op="ge", values=[9])]])
    proposal = dict(name="次数", unit="次", fact=dict(table="Q", day="day", keys=["tag"]),
                    variants=[dict(left=term, right=None, population=[])])
    # Producer wire for an audited local revision. The active position is in
    # the old formula tree, the replacement has a distinct physical citation.
    review.claims = [dict(effect=digest(effects(proposal)[0]), quote=fixed.cite(book),
                          support={fixed.slot: [fixed.cite(book), other.cite(book)]}, conditions=[],
                          corrections=[dict(prior=old.occurrence(book), source=fixed.occurrence(book))])]
    bind_claims(memory, proposal, review)
    [binding] = memory.ledger["bindings"].values()
    assert binding["ref"] == fixed.cite(book)
    assert memory.ledger["claims"][0]["bindings"] == [binding["id"]]
    review.claims[0].pop("corrections")
    bind_claims(memory, proposal, review)
    assert not memory.ledger["bindings"]


def test_projection_receipt_tracks_both_sides_but_ignores_an_unrelated_catalog_change():
    from app.tally.host.learn_claim_evidence import dependencies, pin_evidence, stale

    tables = {t: dict(table=t, snapshot_id="v1", columns={"k": "TEXT"}) for t in ("in", "out", "other")}
    data = dict(object="track", materials="核对到场和登记。", tables=tables, zone="UTC")
    memory = Knowledge(data, SimpleNamespace(uid="verify", actor="clerk", incoming={}, revision=1), Sources(data))
    probe = dict(tool="check_correspondence", table="in", args=dict(other_table="out"), status="observed")
    pin_evidence(memory, {"probes": [probe]})
    pins = memory.ledger["probe_refs"][0]["pins"]
    assert set(pins) == {"in", "out"}
    tables["other"]["snapshot_id"] = "v2"
    assert not stale(pins, dependencies(tables, "UTC"))
    assert stale(pins, dependencies(tables, "Asia/Shanghai"))
    tables["out"]["snapshot_id"] = "v3"
    assert stale(pins, dependencies(tables, "UTC"))

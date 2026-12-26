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

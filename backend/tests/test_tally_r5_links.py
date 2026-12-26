"""Interoperability between answer events and the current evidence view."""
import pytest

from app.tally.host.learn_claim_evidence import bound
from app.tally.host.learn_claims import append_event
from tests.test_tally_r5_decision import resume, start, store


def interview(name, field, first, second):
    data = start(name)
    parts = [f"分子是否排除 {field}={x}" for x in (first, second)]
    data["materials"] = " 待定。".join(parts) + " 待定。"
    data, mem, review = resume(data)
    row = mem.issue("left."+field, "decision", "，".join(parts)+"？",
                    refs=[mem.book.cite(x+" 待定") for x in parts])
    mem.asked(row, row["question"])
    return store(data, mem, review), row["id"]


@pytest.fixture(params=[("装订", "mark", "P", "F"), ("曲目", "band", "G", "N")])
def offer(request):
    name, field, x, y = request.param
    saved, target = interview(name, field, x, y)
    return saved, target, f"分子排除 {field}={x}", f"分子排除 {field}={y}"


def test_partial_answer_retains_interview_in_model_context(offer):
    saved, key, one, two = offer
    state, mem, review = resume(saved, one+"；"+two+" 暂缓。", issue=key, discover=True)
    _, restored, _ = resume(store(state, mem, review), discover=True)
    unasked, = restored.pending()
    assert unasked["parent"] == key and not unasked["asked"]
    pending, = restored.snapshot(False)["待核"]
    assert pending["已访谈"] and pending["id"] == unasked["id"]
    assert len([e for e in restored.ledger["events"] if e["kind"] == "asked"]) == 1


@pytest.mark.parametrize("reverse", [True, False])
def test_withdraw_one_answer_invalidates_only_its_own_evidence(offer, reverse):
    saved, key, one, two = offer
    state, mem, review = resume(saved, two+"；"+one if reverse else one+"；"+two,
                                issue=key, discover=True)
    assert not mem.pending() and len(list(mem.answer_parts())) == 2
    refs = {}
    for row in mem.issues:
        need = mem.locate(row["support"][0])
        refs[row["id"]] = bound(mem, need, need.cite(mem.book))
        assert refs[row["id"]]["issues"] == [row["id"]]
        assert bound(mem, need, mem.new["ref"])["issues"] == [row["id"]]
    # Exercise the same immutable event as a verified binding. No trial or approval is fabricated.
    append_event(mem.ledger, "bindings", {"added": list(refs.values()), "removed": []})
    mem.ledger["bindings"] = {b["id"]: b for b in refs.values()}
    original = store(state, mem, review)
    state, after, review = resume(original, "撤回原决定。", issue=key, kind="correction", discover=True)
    assert [row["id"] for row in after.pending()] == [key]
    reloaded = store(state, after, review)
    _, later, _ = resume(reloaded, discover=True)
    kept, = [b for uid, b in refs.items() if uid != key]
    assert later.ledger["bindings"] == {kept["id"]: kept}
    assert later.ledger["events"][:len(original["knowledge"]["events"])] == original["knowledge"]["events"]

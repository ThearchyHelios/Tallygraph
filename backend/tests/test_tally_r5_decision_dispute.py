"""An actual pair of contradictory assertions is not a free choice on the same field."""
from copy import deepcopy

import pytest

from app.tally.host.learn_knowledge import offered_choices
from app.tally.host.learn_review import differing, effects
from tests.test_tally_r5_decision import draft, predicate, resume, start, store


DISPUTES = [("港口靠泊", "dock", "pier", "quay"), ("乐器清点", "wood", "maple", "spruce")]


def declarations(domain, reverse=False, extra=""):
    name, field, a, b = domain
    state = start(name)
    for table in state["tables"].values():
        table["columns"][field] = "TEXT"
    lines = [f"总体限定 {field}={v}" for v in (a, b)]
    state["materials"] = "统计记录数。" + "。".join(lines) + "。" + extra
    variants = [dict(meaning=v, quote=line, population=[[predicate(field, "eq", v)]],
                     left=dict(op="count", field=None, where=[]), right=None)
                for v, line in zip((a, b), lines)]
    if reverse:
        variants.reverse()
    proposal = dict(draft(*variants), name=name, unit="", question=f"总体按 {field} 的哪种解释执行？")
    return state, proposal


def offered(mem, prop, refs=()):
    plans = effects(prop)
    paths = differing(plans)
    return mem.issue(paths[0], "decision", prop["question"], refs=refs, paths=paths, options=plans)


@pytest.mark.parametrize("domain", DISPUTES)
@pytest.mark.parametrize("cited", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_dispute_and_its_contrast_are_one_interview(domain, cited, reverse):
    state, prop = declarations(domain, reverse)
    data, mem, rev = resume(state, discover=True)
    original, = mem.pending()
    assert original["state"] == "conflict" and len(original["conflicts"]) == 1
    pair, = original["conflicts"]
    assert len(set(tuple(p) for p in pair)) == 2
    refs = list(reversed(pair)) if cited else []
    row = offered(mem, prop, refs)
    assert row is original and len(mem.pending()) == 1, mem.issues
    assert row["question"] == prop["question"] and row["options"] == 2
    mem.asked(row, prop["question"])
    saved = store(data, mem, rev, prop)
    offer = offered_choices(saved, row["id"])
    assert offer and offer["variants"] == prop["variants"]
    saved["proposal"]["variants"].reverse()
    data, mem, rev = resume(saved, "总体我选择第二项", issue=row["id"], discover=True)
    assert not mem.pending() and not rev.conflicts, mem.issues
    assert mem.new["choice"] == 1 and mem.new["applies"] == ["population."+domain[1]]
    chosen, = mem.issues
    assert len(chosen["support"]) == 1
    assert mem.locate(chosen["support"][0]).value == prop["variants"][1]["meaning"]
    result = dict(prop, variants=[prop["variants"][1]], question="")
    assert not mem.protect(result) and mem.protect(dict(result, variants=[prop["variants"][0]]))
    ref = mem.book.cite(result["variants"][0]["quote"])
    assert not rev.check(dict(proposal=result, locations=[ref[:2]]), {})
    assert [c["clause"] for c in rev.claims[0]["conditions"]] == [ref]
    later, restored, _ = resume(store(data, mem, rev, result), discover=True)
    assert not restored.pending() and not offered_choices(later, row["id"])
    assert sum(e["kind"] == "asked" for e in restored.ledger["events"]) == 1


@pytest.mark.parametrize("domain", DISPUTES)
@pytest.mark.parametrize("other", ["one", "both", "position", "duplicate", "third", "independent"])
def test_neither_the_slot_nor_a_shared_citation_can_merge_an_independent_issue(domain, other):
    state, prop = declarations(domain)
    _, mem, _ = resume(state, discover=True)
    dispute, = mem.pending()
    original = deepcopy(dispute)
    one, two = prop["variants"]
    if other == "position":
        for variant in prop["variants"]:
            variant["left"]["where"] = variant["population"]
            variant["population"] = []
    elif other == "duplicate":
        prop["variants"] = [one, deepcopy(one), two]
    elif other == "third":
        extra = deepcopy(one)
        extra["population"][0][0]["values"] = ["unexpected"]
        prop["variants"].append(extra)
    else:
        two["population"][0][0]["values"] = ["unrelated"]
        if other in ("both", "independent"):
            one["population"][0][0]["values"] = ["elsewhere"]
    refs = [] if other == "independent" else list(dispute["refs"])
    question = offered(mem, prop, refs)
    assert question is not dispute and dispute == original
    assert len(mem.pending()) == 2


@pytest.mark.parametrize("domain", DISPUTES)
def test_refusal_preserves_the_conflict_and_its_original_display(domain):
    state, prop = declarations(domain)
    data, mem, rev = resume(state, discover=True)
    row = offered(mem, prop)
    mem.asked(row, row["question"])
    saved = store(data, mem, rev, prop)
    data, mem, rev = resume(saved, "我不同意第一项", issue=row["id"], discover=True)
    assert mem.new["state"] != "decision" and not mem.new["applies"]
    pending, = mem.pending()
    assert rev.conflicts and pending["conflicts"] and pending["id"] == row["id"]
    assert offered(mem, dict(prop, variants=list(reversed(prop["variants"])))) is pending
    reopened = store(data, mem, rev)
    assert offered_choices(reopened, row["id"])["variants"] == prop["variants"]
    assert sum(e["kind"] == "asked" for e in mem.ledger["events"]) == 1
    corrupted = deepcopy(reopened)
    corrupted["knowledge"]["issues"][0]["conflicts"][0].reverse()
    assert not offered_choices(corrupted, row["id"])


@pytest.mark.parametrize("domain", DISPUTES)
def test_discovering_conflict_after_the_offer_keeps_only_the_matching_question(domain):
    state, prop = declarations(domain)
    _, mem, rev = resume(state)
    item = offered(mem, prop)
    other = deepcopy(prop)
    other["variants"][0]["population"][0][0]["values"] = ["elsewhere"]
    separate = offered(mem, other)
    assert separate is not item
    rev.discover([])
    assert mem.pending() == [item, separate]
    assert item["conflicts"] and not separate.get("conflicts")


@pytest.mark.parametrize("domain", DISPUTES)
@pytest.mark.parametrize("kind", ["same", "other", "wrong_role", "one_ref", "unrelated_ref"])
def test_display_does_not_lend_authority_to_unrelated_words_or_sources(domain, kind):
    _, field, a, b = domain
    state, prop = declarations(domain, extra="原文附录。")
    _, mem, _ = resume(state, discover=True)
    row, = mem.pending()
    refs = []
    if kind in ("same", "other"):
        prop["question"] = f"总体以 {field}={a} 还是 {field}={b if kind == 'same' else 'wrong'} 为准？"
    elif kind == "wrong_role":
        prop["question"] = f"第二输入使用 {field} 的哪种口径？"
    elif kind == "one_ref":
        refs = [row["refs"][0]]
    elif kind == "unrelated_ref":
        refs = [mem.book.cite("原文附录")]
    candidate = offered(mem, prop, refs)
    assert (candidate is row) == (kind == "same")


@pytest.mark.parametrize("domain", DISPUTES)
def test_shared_source_does_not_let_one_pair_settle_a_third_declaration(domain):
    field = domain[1]
    state, prop = declarations(domain, extra=f"总体限定 {field}=different。")
    data, mem, rev = resume(state, discover=True)
    first, second = mem.pending()
    assert first["conflicts"][0][0] == second["conflicts"][0][0]
    assert offered(mem, prop) is first
    mem.asked(first, first["question"])
    saved = store(data, mem, rev, prop)
    _, later, _ = resume(saved, "选择第一项", issue=first["id"], discover=True)
    assert later.new["state"] == "decision"
    assert [row["id"] for row in later.pending()] == [second["id"]]

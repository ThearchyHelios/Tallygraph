"""Changes and split answers must be justified by the original interview."""
from copy import deepcopy

import pytest

from app.tally.host.learn_claims import signature, statements
from app.tally.host.learn_knowledge import offered_choices
from tests.test_tally_r5_decision import draft, predicate, resume, start, store
from tests.test_tally_r5_decision_dispute import declarations, offered


DOMAINS = [("纺织回收", "fiber", "linen", "hemp"), ("冰川调查", "ridge", "north", "south")]


def opened(domain, reverse=False, sibling=False):
    other = "分子是否排除 mark=N 待定。" if sibling else ""
    state, prop = declarations(domain, reverse, extra=other)
    data, mem, review = resume(state, discover=True)
    row = offered(mem, prop)
    assert row["conflicts"] and len(mem.pending()) == 1 + sibling
    mem.asked(row, prop["question"])
    state = store(data, mem, review, prop)
    assert offered_choices(state, row["id"])["variants"] == prop["variants"]
    return state, row["id"], prop


def decided(domain, reverse=False):
    state, key, prop = opened(domain, reverse)
    data, mem, review = resume(state, "我选择第一项。", issue=key, discover=True)
    assert mem.new["choice"] == 0 and not mem.pending()
    chosen = dict(prop, variants=[prop["variants"][0]], question="")
    saved = store(data, mem, review, chosen)
    restored = store(*resume(saved, discover=True), chosen)
    assert not restored["progress"]["issue_id"]
    return restored, key, prop


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("reply", [
    "我改选第二项。", "我改选第二项，即总体 {f}={b}。",
    "我改选第二项（总体 {f}={b}）。", "总体 {f} 改选第二项。", "我改选总体 {f}={b}。",
])
def test_change_uses_original_interview_and_keeps_the_new_support(domain, reverse, reply):
    state, key, prop = decided(domain, reverse)
    previous = deepcopy(state["knowledge"]["events"])
    path = "population."+domain[1]
    chosen = prop["variants"][1]
    text = reply.format(f=domain[1], b=chosen["meaning"])
    data, mem, review = resume(state, text, kind="correction", scope=path, discover=True)
    old, new = mem.answers
    assert new["state"] == "decision" and new["applies"] == [path], new
    assert old["state"] == "superseded" and old["until"] == new["revision"]
    assert old["interview"] == new["interview"] and new["issue_id"] == key
    assert new["choice"] == 1 and new["replaces"] == old["revision"]
    assert [p["current"] for p in mem.ledger["excluded"]] == [False, True]
    assert not mem.pending() and not review.conflicts
    assert mem.locate(mem.issues[0]["support"][0]).value == chosen["meaning"]
    result = dict(prop, variants=[chosen], question="")
    assert not mem.protect(result) and mem.protect(state["proposal"])
    assert not review.check(dict(proposal=result, locations=[mem.book.cite(chosen["quote"])[:2]]), {})
    saved = store(data, mem, review, result)
    _, restored, _ = resume(saved, discover=True)
    assert restored.ledger["events"][:len(previous)] == previous
    assert sum(e["kind"] == "asked" for e in restored.ledger["events"]) == 1
    assert restored.answers == mem.answers and not restored.pending()


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,scope", [
    ("我改选第二项，即总体 {f}={a}。", ""), ("我改选第二项，即分母 {f}={b}。", ""),
    ("我反对改选第二项。", ""), ("我改选第二项，暂不决定。", ""),
    ("总体 {f} 改选第二项。", "left.{f}"), ("我改选第二项，因为总体 {f}={a}。", ""),
    ("我改选第二项，即总体 {f}=missing。", ""), ("我改选第一项，改选第二项。", ""),
    ("别人改选第二项。", ""), ("我改选第二项。", "stale"),
])
def test_unproved_change_never_revokes_the_previous_vote(domain, reply, scope):
    state, key, prop = decided(domain)
    if scope == "stale":
        state["tables"]["items"]["snapshot_id"] = "changed"
        scope = ""
    text = reply.format(f=domain[1], a=domain[2], b=domain[3])
    _, mem, _ = resume(state, text, kind="correction", scope=scope.format(f=domain[1]), discover=True)
    assert mem.answers[0]["state"] == "decision" and not mem.new["applies"]
    assert mem.issues[0]["id"] == key and mem.issues[0]["state"] == "decided"
    assert mem.ledger["excluded"][0]["current"] and mem.protect(dict(prop, variants=[prop["variants"][1]]))


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("held_first", [True, False])
def test_partial_vote_has_one_contiguous_basis_including_its_qualification(domain, held_first):
    state, key, prop = opened(domain, sibling=True)
    vote = f"我选择第二项，即总体 {domain[1]}={domain[3]}"
    held = "分子排除 mark=N 暂缓"
    reply = "；".join([held, vote] if held_first else [vote, held])
    data, mem, review = resume(state, reply, issue=key, discover=True)
    assert mem.new["state"] == "decision" and mem.new["choice"] == 1, mem.new
    assert mem.new["partial"] and mem.new["applies"] == ["population."+domain[1]]
    assert mem.book.read(mem.new["basis"]) == vote and mem.book.read(mem.new["selector"]) == "第二项"
    assert mem.unusable(mem.book.cite(held)) and not review.conflicts
    pending, = mem.pending()
    assert pending["slot"] == "left.mark"
    saved = store(data, mem, review, dict(prop, variants=[prop["variants"][1]], question=""))
    _, later, _ = resume(saved, discover=True)
    assert later.pending() == [pending] and later.answers == mem.answers


def joined(domain, *, ambiguous=False, goal=""):
    name, field, a, b = domain
    data = start(name)
    for table in data["tables"].values():
        table["columns"][field] = "TEXT"
    questions = [f"分子是否排除 {field}={a}",
                 f"分母是否排除 {field}={a}" if ambiguous else f"分子是否排除 {field}={b}"]
    lines = [q+" 待定" for q in questions]
    data["materials"] = goal + "。".join(lines)+"。"
    data, mem, rev = resume(data)
    row = mem.issue("left."+field, "decision", "，".join(questions)+"？",
                    refs=[mem.book.cite(line) for line in lines])
    mem.asked(row, row["question"])
    return store(data, mem, rev), row["id"]


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,count", [
    ("分子排除 {f}={a}；分子排除 {f}={b}", 2),
    ("我选择 {f}!={a}；我选择 {f}!={b}", 2),
    ("分子排除 {f}={a}；我选择 {f}!={b}", 2),
    ("我选择 {f}!={b}；分子排除 {f}={a} 暂缓", 1),
    ("分子排除 {f}={a}；我反对 {f}!={b}", 1),
    ("我选择 {f}!={a}", 1),
])
def test_compound_keeps_the_original_signed_assertions_and_only_live_spans(domain, reply, count):
    state, key = joined(domain)
    path = "left."+domain[1]
    text = reply.format(f=domain[1], a=domain[2], b=domain[3])
    data, mem, review = resume(state, text, issue=key, scope=path, discover=True)
    assert mem.new["state"] == "decision" and mem.new["applies"] == [path], (mem.new, statements(text, mem.book))
    assert len(mem.pending()) == 2-count and bool(mem.new.get("partial")) == (count == 1)
    assert len(list(mem.answer_parts())) == count
    for row in mem.issues:
        if row["state"] == "decided":
            answer = mem.answer_for(row)
            claim = mem.locate(row["support"][0])
            assert answer["assertion"] == signature(claim) and claim.slot == path
            assert claim.value in mem.book.read(answer["basis"])
    _, restored, _ = resume(store(data, mem, review), discover=True)
    assert restored.answers == mem.answers and restored.pending() == mem.pending()
    assert sum(e["kind"] == "asked" for e in restored.ledger["events"]) == 1


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,ambiguous", [
    ("我选择 {f}!={a}", True), ("我选择 {f}={b}", False), ("我反对 {f}!={a}", False),
    ("我选择 {f}!=other", False), ("我选择分母 {f}!={a}", False),
    ("我选择 {f}!={a}；我反对 {f}!={a}", False), ("我选择第一项", False),
])
def test_neither_an_ambiguous_attribute_nor_a_different_assertion_can_decide(domain, reply, ambiguous):
    state, key = joined(domain, ambiguous=ambiguous)
    text = reply.format(f=domain[1], a=domain[2], b=domain[3])
    _, mem, _ = resume(state, text, issue=key, discover=True)
    assert not mem.new["applies"] and mem.new["state"] != "decision"
    assert mem.pending() and not mem.ledger["excluded"]

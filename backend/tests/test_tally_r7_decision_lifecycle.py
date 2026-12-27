"""Live choices can be revised, challenged and restored independently."""
from copy import deepcopy

import pytest

from tests.test_tally_r5_decision import resume, store
from tests.test_tally_r5_decision_compound import compound
from tests.test_tally_r6_decision import asked, commit_vote, offer, paired_interview, reply, save
from tests.test_tally_r7_decision import check, ratio


@pytest.mark.parametrize("text", [
    "我反对第一输入改选第二项", "我不同意第一输入改选第二项", "我拒绝分子改选第二项",
    "第一输入反对改选第二项", "我不赞成第一输入改选第二项", "转述：第一输入改选第二项",
])
@pytest.mark.parametrize("existing", [False, True])
def test_change_nested_under_objection_is_not_a_vote(existing, text):
    state = asked(offer())
    if existing:
        state = commit_vote(state)
    uid = state["knowledge"]["issues"][0]["id"]
    memory, work = reply(state, text, kind="correction" if existing else "decision", issue_id=uid)
    assert memory.new["state"] != "decision" and "choice" not in memory.new
    if existing:
        assert memory.answers[0]["state"] == "decision" and memory.ledger["excluded"][0]["current"]
        assert memory.issues[0]["answer"] == 2
    else:
        assert memory.pending() and not memory.ledger["excluded"]
    assert memory.book.read(memory.new["ref"]) == text
    check(save(memory, work))


@pytest.mark.parametrize("kind", ["correction", "decision"])
@pytest.mark.parametrize("suffix,valid", [
    ("我改选第二项", True), ("改选第二项，即温度 > 6", True),
    ("改选第二项，即温度 >= 6", False), ("第二项", False), ("我改选第一项", False),
])
def test_only_a_separate_compatible_positive_act_can_replace_a_vote(kind, suffix, valid):
    state = commit_vote(asked(offer()))
    text = "我反对第一项，" + suffix
    memory, work = reply(state, text, kind=kind)
    old, latest = memory.answers
    if not valid:
        assert old["state"] == "decision" and "choice" not in latest
        return
    assert old["state"] == "superseded" and old["until"] == latest["revision"]
    assert latest["choice"] == 1 and latest["replaces"] == old["revision"]
    assert memory.book.read(latest["ref"]) == text
    assert latest["interview"] == old["interview"] and latest["display"] == old["display"]
    assert [x["current"] for x in memory.ledger["excluded"]] == [False, True]
    assert memory.protect(work["proposal"])
    work["proposal"]["variants"] = [deepcopy(memory.display(memory.issues[0])["variants"][1])]
    assert not memory.protect(work["proposal"])
    check(save(memory, work))


def voted_ratio():
    memory, state = reply(paired_interview(), "分子温度 >= 6，分母重量 > 3")
    assert not memory.pending() and len(memory.new["parts"]) == 2
    return save(memory, dict(state, progress={"issue_id": ""}, proposal=ratio()))


@pytest.mark.parametrize("index,statement", [(0, "分子温度 >= 6"), (1, "分母重量 > 3")])
def test_a_withdrawn_component_requires_an_explicit_new_act_on_the_same_claim(index, statement):
    original = voted_ratio()
    uid = original["knowledge"]["issues"][index]["id"]
    memory, data = reply(original, "我撤回之前的决定", kind="correction", issue_id=uid)
    assert memory.new["state"] == "withdrawal" and memory.pending() == [memory.issues[index]]
    saved = save(memory, data)
    for text in ("是", "分子温度 >= 6" if index else "分母重量 > 3"):
        stale, _ = reply(saved, text, issue_id=uid)
        assert stale.new["state"] != "decision" and stale.pending()
    recovered, work = reply(saved, statement, issue_id=uid)
    assert recovered.new["state"] == "decision" and not recovered.pending(), recovered.new
    assert recovered.issues[index]["answer"] == 4
    assert recovered.issues[1-index]["answer"] == 2
    assert len([e for e in recovered.ledger["events"] if e["kind"] == "asked"]) == 1
    check(save(recovered, work))


def test_two_independent_retractions_in_one_reply_preserve_both_objects():
    state = voted_ratio()
    text = "分母撤回之前的决定；分子撤回之前的决定"
    memory, work = reply(state, text, kind="correction")
    assert memory.new["state"] == "withdrawal" and memory.new["change"] == "changed"
    assert memory.pending() == memory.issues
    assert [p["state"] for p in memory.answers[0]["parts"]] == ["withdrawn", "withdrawn"]
    assert all(p["withdraws"] == 2 for p in memory.new["parts"])
    assert [memory.book.read(p["basis"]) for p in memory.new["parts"]] == text.split("；")
    assert memory.book.read(memory.new["ref"]) == text
    assert all(p["until"] == 3 for p in memory.answers[0]["parts"])
    check(save(memory, work))


def test_same_column_different_exclusions_do_not_challenge_each_other():
    state, key = compound(both=True)
    data, memory, review = resume(state, "分子排除 mark=R；分子排除 mark=S", issue=key, discover=True)
    saved = store(data, memory, review)
    assert not memory.pending()
    _, later, _ = resume(saved, "我确认分子排除 mark=R")
    assert not later.pending() and later.new["state"] == "confirmation", later.new
    assert later.new["issue_id"] == key and later.new["confirms"] == 2
    assert later.answers[0] == saved["knowledge"]["answers"][0]


def test_separately_recorded_component_retracts_under_the_only_actual_interview():
    state, key = compound(both=False)
    data, memory, review = resume(state, "分子排除 mark=R；分子排除 mark=S", issue=key, discover=True)
    saved = store(data, memory, review)
    other, = [r for r in memory.issues if r["id"] != key]
    prior = memory.answer_for(other)
    data, later, review = resume(saved, "我撤回原决定", kind="correction", issue=other["id"])
    assert later.new["state"] == "withdrawal" and later.new["interview"] == prior["interview"]
    assert [r["id"] for r in later.pending()] == [other["id"]]
    held = store(data, later, review)
    _, restored, _ = resume(held, "分子排除 mark=S", issue=other["id"])
    assert not restored.pending()
    assert restored.answer_for(restored.issues[0])["revision"] == 2
    assert restored.answer_for(restored.issues[1])["revision"] == 4
    assert sum(e["kind"] == "asked" for e in restored.ledger["events"]) == 1


def test_rejecting_a_filter_does_not_confirm_any_other_filter():
    state, key = compound(both=False)
    data, memory, review = resume(state, "否", issue=key)
    assert memory.issues[0]["polar"] is False
    saved = store(data, memory, review)
    _, later, _ = resume(saved, "我确认分子排除 mark=S", issue=key)
    assert later.new["state"] != "confirmation" and not later.new["applies"]
    assert later.issues[0]["polar"] is False and later.issues[0]["answer"] == 2

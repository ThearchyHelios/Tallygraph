"""Identity, addressed effects and changes on an existing, proven choice."""
from copy import deepcopy

import pytest

from app.tally.host.learn_knowledge import offered_choices
from app.tally.host.learn_review import effects
from tests.test_tally_r6_decision import asked, atom, commit_vote, offer, reply, save, turn
from tests.test_tally_r7_decision import check


def test_display_projects_the_asked_effect_only_and_keeps_the_full_calculation():
    prop = offer()
    for variant, code in zip(prop["variants"], ("A", "B")):
        variant["right"] = dict(op="count", field=None, where=[[atom("编号", "eq", code)]])
    state = asked(prop)
    uid = state["progress"]["issue_id"]
    shown = offered_choices(state, uid, include_execution=True)
    memory, _ = reply(state, "我选择第二项")
    assert memory.new["state"] == "decision"
    assert memory.new["applies"] == ["left.温度"]
    assert all(x["paths"] == memory.new["applies"] for x in shown["execution"])
    assert '分母 计数（条件 "编号" = "B"）' in shown["execution"][1]["summary"]
    other, = memory.pending()
    assert other["slot"] == "right.编号"


def test_reordered_offer_cannot_join_two_distinct_business_questions_at_one_position():
    prop = offer()
    state = dict(materials="入库温度待确认。配货温度待确认。", object="local",
                 tables={"T1": {"columns": {"温度": "INT"}}})
    memory = turn(state, 1)
    inbound, dispatch = [memory.book.reference(p) for p in memory.book.parts]
    plans = effects(prop)
    first = memory.issue("left.温度", "decision", "入库温度如何计入？", refs=[inbound], options=plans)
    memory.asked(first, first["question"])
    assert memory.issue("left.温度", "decision", "入库温度按哪项？",
                        refs=[inbound], options=plans[::-1]) is first
    other = memory.issue("left.温度", "decision", "配货温度按哪项？", refs=[dispatch], options=plans)
    assert other["id"] != first["id"] and first["refs"] == [inbound]
    assert len(memory.pending()) == 2 and not other["asked"]


def test_a_false_numbered_explanation_in_the_actual_interview_has_no_authority():
    prop = offer()
    state = dict(materials="温度限值待确认。", object="local", tables={"T1": {"columns": {"温度": "INT"}}})
    memory = turn(state, 1)
    question = "第一项：温度 > 6，第二项：温度 >= 6。"
    row = memory.issue("left.温度", "decision", question, options=effects(prop))
    memory.asked(row, question)
    saved = save(memory, dict(state, proposal=prop, question=question, progress={"issue_id": row["id"]}))
    assert not offered_choices(saved, row["id"])
    unresolved, _ = reply(saved, "第一项")
    assert unresolved.pending() and unresolved.new["state"] != "decision"
    assert not unresolved.ledger["excluded"]
    amended = turn(saved, 2)
    target = amended.issue("left.温度", "decision", prop["question"], options=effects(prop))
    assert target["id"] == row["id"]
    amended.asked(target, prop["question"])
    recovered = save(amended, dict(saved, question=prop["question"]))
    assert offered_choices(recovered, target["id"])["revision"] == 2
    check(commit_vote(recovered))


def test_direct_answer_without_a_menu_still_binds_the_executed_condition():
    state = dict(materials="温度限值待确认。", object="local", tables={"T1": {"columns": {"温度": "INT"}}})
    memory = turn(state, 1)
    question = "第一输入温度 >= 6 是否采用？"
    row = memory.issue("left.温度", "decision", question)
    memory.asked(row, question)
    saved = save(memory, dict(state, question=question, progress={"issue_id": row["id"]}))
    current, work = reply(saved, "第一输入温度 >= 6")
    assert current.new["state"] == "decision"
    prop = offer()
    chosen = dict(prop, variants=prop["variants"][:1], question="")
    other = dict(prop, variants=prop["variants"][1:], question="")
    assert not current.protect(chosen)
    assert current.protect(other)
    accepted = save(current, dict(work, proposal=chosen))
    check(accepted)
    check(dict(accepted, proposal=other), "left.温度")


@pytest.mark.parametrize("op,index", [(">=", 0), (">", 1)])
def test_an_explicit_correction_matching_the_display_keeps_its_identity(op, index):
    state = commit_vote(asked(offer()))
    uid = state["knowledge"]["issues"][0]["id"]
    memory, work = reply(state, f"第一输入温度 {op} 6", kind="correction", issue_id=uid)
    old, new = memory.answers
    assert new["state"] == ("decision" if index else "confirmation")
    assert old["display"] == new["display"] and old["interview"] == new["interview"]
    assert new["change"] == ("changed" if index else "unchanged")
    assert len(memory.issues) == 1 and not memory.pending()
    if index:
        assert old["state"] == "superseded" and new["replaces"] == 2 and new["choice"] == index
        work["proposal"]["variants"] = [deepcopy(memory.display(memory.issues[0])["variants"][index])]
    else:
        assert new["confirms"] == 2 and memory.issues[0]["answer"] == 2
    assert not memory.protect(work["proposal"])
    check(save(memory, work))


def test_an_upper_endpoint_cannot_silently_retire_the_confirmed_lower_endpoint():
    state = commit_vote(asked(offer()))
    uid = state["knowledge"]["issues"][0]["id"]
    memory, _ = reply(state, "第一输入温度 <= 8", kind="correction", issue_id=uid)
    assert memory.answers[0]["state"] == "decision" and "replaces" not in memory.new
    assert memory.issues[0]["answer"] == 2 and memory.ledger["excluded"][0]["current"]


def test_an_applied_correction_is_checked_against_the_new_predicate():
    state = commit_vote(asked(offer()))
    uid = state["knowledge"]["issues"][0]["id"]
    memory, work = reply(state, "第一输入温度 >= 8", kind="correction", issue_id=uid)
    assert memory.new["state"] == "correction" and memory.new["replaces"] == 2
    prop = offer(threshold=8)
    work["proposal"] = dict(prop, question="", variants=prop["variants"][:1])
    assert not memory.protect(work["proposal"])
    memory.check_reports(work["proposal"])
    assert not memory.pending()
    saved = save(memory, work)
    check(saved)
    gap, = check(dict(saved, proposal=state["proposal"]), "left.温度")
    assert gap["issue_id"] == uid and gap["ref"] == memory.new["ref"]
    check(state)
    retired, data = reply(saved, "我撤回原决定", kind="correction", issue_id=uid)
    assert retired.new["state"] == "withdrawal" and retired.new["withdraws"] == 3
    assert retired.answers[0]["state"] == "superseded" and retired.pending()
    check(save(retired, data))

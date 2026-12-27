"""An accepted effect includes where the predicate actually applies."""
from copy import deepcopy

import pytest

from app.tally.host.learn_knowledge import offered_choices
from tests.test_tally_r6_decision import asked, atom, commit_vote, offer, turn
from tests.test_tally_r7_decision import check


@pytest.mark.parametrize("index", [0, 1])
def test_an_extra_branch_cannot_bypass_a_required_endpoint(index):
    state = commit_vote(asked(offer()), ("第一项", "第二项")[index], index)
    rule = state["proposal"]["variants"][0]
    rule["meaning"] = "入库统计"
    test = rule["left"]["where"][0][0]
    guard = atom("编号", "present")
    rule["left"]["where"] = [[guard, test]]
    check(state)
    rule["left"]["where"] = [[guard], [test]]
    check(state, "left.温度")
    rule["left"]["where"] = [[test, guard]]
    check(state)


def test_preserve_the_other_conditions_under_which_a_selection_applied():
    prop = offer()
    a, b = atom("编号", "eq", "A"), atom("编号", "eq", "B")
    for rule in prop["variants"]:
        first = rule["left"]["where"][0][0]
        rule["left"]["where"] = [[first, a], [b]]
        rule["meaning"] = "分区计数"
    state = commit_vote(asked(prop))
    check(state)
    (predicate, _), _ = state["proposal"]["variants"][0]["left"]["where"]
    state["proposal"]["variants"][0]["left"]["where"] = [[predicate, b], [a]]
    check(state, "left.温度")


def test_single_variant_description_cannot_borrow_a_fixed_denominator():
    prop = offer()
    for rule in prop["variants"]:
        rule["right"] = dict(op="count", field=None, where=[[atom("温度", "gt", 6)]])
    state = commit_vote(asked(prop))
    changed = deepcopy(state["proposal"])
    changed["variants"][0]["meaning"] = "温度 > 6"
    check(dict(state, proposal=changed), "left.温度")
    assert turn(state, 3).protect(changed)
    changed["variants"][0]["meaning"] = "分母温度 > 6"
    check(dict(state, proposal=changed))
    assert not turn(state, 3).protect(changed)


def test_original_order_and_words_are_not_mutable_through_a_returned_offer():
    state = asked(offer())
    uid = state["progress"]["issue_id"]
    saved = deepcopy(state)
    first = offered_choices(state, uid, include_execution=True)
    first["variants"].reverse()
    first["execution"][1]["paths"].clear()
    assert saved == state
    assert offered_choices(state, uid)["variants"] == state["proposal"]["variants"]
    check(commit_vote(state))

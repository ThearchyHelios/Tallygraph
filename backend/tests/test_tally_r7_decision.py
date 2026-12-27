"""S20. Replay the actual local interview, including a split ratio decision."""
from copy import deepcopy

import pytest

from app.tally.host.learn_knowledge import decision_gaps, unusable
from app.tally.host.learn_sources import Sources, ref
from tests.test_tally_r6_decision import (
    asked, atom, commit_vote, offer, paired_interview, reply, save, turn,
)


def check(state, *slots):
    before = deepcopy(state)
    gaps = decision_gaps(state)
    assert [g["slot"] for g in gaps] == list(slots), gaps
    assert all(g["issue_id"] and "请" in g["reason"] for g in gaps)
    assert decision_gaps(state) == gaps
    book = Sources(state)
    assert decision_gaps(state, book=book) == gaps
    assert not book.calls and not book.shown
    assert state == before
    return gaps


@pytest.mark.parametrize("index", [0, 1])
def test_read_current_vote_from_events_not_last_draft_or_cached_rows(index):
    original = asked(offer())
    check(original)
    saved = commit_vote(original, ("采用第一项", "温度 > 6")[index], index)
    check(saved)
    wrong = deepcopy(saved)
    wrong["proposal"]["variants"] = [original["proposal"]["variants"][1-index]]
    wrong["knowledge"]["issues"].clear()
    wrong["knowledge"]["answers"].clear()
    gap, = check(wrong, "left.温度")
    assert gap["issue_id"] == original["progress"]["issue_id"]
    assert gap["ref"] == saved["knowledge"]["answers"][0]["ref"]
    assert turn(saved, 3).protect(wrong["proposal"])
    changed = commit_vote(saved, ("改选第二项", "改选第一项")[index], 1-index, kind="correction")
    check(changed)
    check(dict(changed, proposal=saved["proposal"]), "left.温度")
    check(dict(changed, proposal=None))
    check(saved)


def test_current_label_and_answer_location_must_agree_with_execution():
    state = commit_vote(asked(offer()))
    state["proposal"]["variants"][0]["meaning"] = "冷藏箱统计"
    check(state)
    state["proposal"]["variants"][0]["meaning"] = "温度 > 6"
    gap, = check(state, "left.温度")
    assert "说明" in gap["reason"]
    state["proposal"]["variants"][0]["meaning"] = "温度 >= 6"
    check(state)
    state["materials"] = state["materials"].replace("第一项", "第二项")
    gap, = check(state, "left.温度")
    assert "原话" in gap["reason"]


def ratio():
    prop = offer(name="冷链重量达标率")
    rule = prop["variants"][0]
    rule.update(right=dict(op="count", field=None, where=[[atom("重量", "gt", 3)]]),
                meaning="入库比率")
    return dict(prop, variants=[rule], question="", unit="%")


@pytest.mark.parametrize("partial", [False, True])
def test_ratio_only_the_effective_answer_part_has_authority(partial):
    text = "分子温度 >= 6，" + ("分母暂缓" if partial else "分母重量 > 3")
    memory, state = reply(paired_interview(), text)
    current = ratio()
    assert memory.new["state"] == "decision" and not memory.protect(current)
    saved = save(memory, dict(state, proposal=current))
    check(saved)
    wrong = deepcopy(current)
    wrong["variants"][0]["right"]["where"] = []
    gaps = check(dict(saved, proposal=wrong), *([] if partial else ["right.重量"]))
    if gaps:
        assert gaps[0]["issue_id"] == memory.issues[1]["id"]
        assert memory.book.read(gaps[0]["ref"]) == "分母重量 > 3"
    else:
        assert memory.pending() == [memory.issues[1]]
    withdrawn, work = reply(saved, "撤回之前的决定", kind="correction",
                            issue_id=memory.issues[0]["id"], scope="left")
    assert withdrawn.new["state"] == "withdrawal"
    work["proposal"]["variants"][0]["left"]["where"] = []
    check(save(withdrawn, work))
    check(saved)


@pytest.mark.parametrize("partial", [False, True])
def test_invalid_answer_spans_use_one_filter_on_save_and_replay(partial):
    left = "分子温度 >= 6"
    right = "分母暂缓" if partial else "分母重量 > 3"
    memory, state = reply(paired_interview(), left+"，"+right)
    saved = save(memory, state)
    withdrawn, work = reply(saved, "撤回原决定", kind="correction", issue_id=memory.issues[0]["id"])
    for study, data, retired in ((memory, saved, False), (withdrawn, save(withdrawn, work), True)):
        before = deepcopy(data)
        start, end, _ = study.answers[0]["ref"]
        for pointer, expected in ((study.book.reference(study.book.parts[0]), False),
                                  (ref(study.book.text, start, start+len(left)), retired),
                                  (ref(study.book.text, end-len(right), end), partial)):
            assert unusable(data["knowledge"]["answers"], pointer) is expected
            assert study.unusable(pointer) is expected
        assert data == before


def test_challenge_is_pending_not_a_second_decision_gap():
    state = commit_vote(asked(offer()))
    memory, work = reply(state, "我反对第一项", kind="unspecified")
    assert memory.pending() and memory.answers[0]["state"] == "decision"
    work["proposal"]["variants"][0]["left"]["where"] = []
    check(save(memory, work))

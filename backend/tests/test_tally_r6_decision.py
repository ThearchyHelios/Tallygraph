"""S15. Only synthetic, local study state and normalized proposals."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import digest
from app.tally.host.learn_decision import executable_choices
from app.tally.host.learn_knowledge import Knowledge, offered_choices
from app.tally.host.learn_review import differing, effects
from app.tally.host.learn_sources import Sources
from app.tally.tsm.knowledge import Proposal


def atom(field, op, *values):
    return dict(field=field, op=op, values=list(values))


def offer(field="温度", threshold=6, *, name="冷藏箱件数"):
    question = f"第一输入的{field}按哪个条件计入？"
    return Proposal(name=name, unit="件", axes={}, question=question,
                    fact=dict(table="T1", keys=["编号"], day="日期"),
                    variants=[dict(meaning=f"{field} {symbol} {threshold}", quote=f"{field}限值",
                                   left=dict(op="count", where=[[atom(field, op, threshold)]]))
                              for op, symbol in (("ge", ">="), ("gt", ">"))]).wire()


def turn(state, revision, **incoming):
    info = SimpleNamespace(uid="local-study", actor="local-owner", revision=revision, incoming=incoming)
    return Knowledge(state, info, Sources(state))


def save(memory, state):
    review = SimpleNamespace(gaps=[], claims=[], restricted=[], exempt=set())
    memory.save(state, review)
    return state


def asked(prop, materials=None):
    field = prop["variants"][0]["left"]["where"][0][0]["field"]
    state = dict(materials=materials or f"{field}限值待确认。", object="local-object",
                 tables={"T1": {"columns": {"编号": "TEXT", "日期": "DATE", field: "INT"}}})
    memory = turn(state, 1)
    plans = effects(prop)
    item = memory.issue("left." + field, "decision", prop["question"], paths=differing(plans), options=plans)
    memory.asked(item, prop["question"])
    state.update(proposal=prop, question=prop["question"], progress={"issue_id": item["id"]})
    return save(memory, state)


def test_original_display_survives_draft_reordering_and_rejects_damaged_event():
    prop = offer()
    state = asked(prop)
    original = executable_choices(prop)
    for i, variant in enumerate(prop["variants"]):
        variant["meaning"] = "错误说明"
        assert original[i]["id"] == digest(effects(prop)[i])
        assert original[i]["paths"] == ["left.温度"]
    assert executable_choices(prop) == original
    prop["variants"].reverse()
    uid = state["progress"]["issue_id"]
    display = offered_choices(state, uid, include_execution=True)
    assert offered_choices(state, uid) == {key: display[key] for key in ("revision", "question", "variants")}
    assert display["revision"] == 1 and display["question"] == prop["question"]
    assert display["execution"] == original
    assert [x["number"] for x in original] == [1, 2]
    assert "≥ 6" in original[0]["summary"] and "> 6" in original[1]["summary"]
    event = next(e for e in state["knowledge"]["events"] if e["kind"] == "options")
    event["value"]["variants"].reverse()
    assert offered_choices(state, uid) is None


def test_readable_ratio_includes_common_scope_full_values_and_branch_relationship():
    prop = offer("航程", 31, name="航运燃料分摊率")
    for option in prop["variants"]:
        option["population"] = [[atom("港区", "in", "A", "A，B", "旧港 ")],
                                [atom("航线", "ne", "B"), atom("舱号", "present")]]
        option["left"].update(op="sum", field="燃料")
        option["right"] = dict(op="sum", field="里程", where=[[atom("取消", "is_null")]])
    choice = executable_choices(prop)[0]
    assert choice["paths"] == ["left.航程"]
    assert '总体 （"港区" 属于 ["A","A，B","旧港 "]） 或 （"航线" ≠ "B" 且 "舱号" 非空）' in choice["summary"]
    assert '分子 对 "燃料" 求和（条件 "航程" ≥ 31）' in choice["summary"]
    assert '分母 对 "里程" 求和（条件 "取消" 为空）' in choice["summary"]


def test_same_atoms_different_logic_and_no_op_text_edits():
    prop = offer()
    first, second = prop["variants"]
    a, b = atom("温度", "lt", 2), atom("批次", "not_in", "D", "F")
    first["left"]["where"] = [[a, b]]
    second["left"]["where"] = [[a], [b]]
    choices = executable_choices(prop)
    assert choices[0]["paths"] == choices[1]["paths"] == ["left.$logic"]
    assert choices[0]["id"] != choices[1]["id"]
    assert " 且 " in choices[0]["summary"] and " 或 " in choices[1]["summary"]
    second["left"]["where"] = [[b, a]]
    choices = executable_choices(prop)
    assert choices[0]["paths"] == [] and choices[0]["id"] == choices[1]["id"]


def reply(state, response, kind="decision", **extra):
    work = deepcopy(state)
    work["materials"] += "\n" + response
    rev = work["knowledge"]["revision"] + 1
    return turn(work, rev, response=response, answer_kind=kind, **extra), work


def commit_vote(state, response="选择第一项", expected=0, **extra):
    memory, work = reply(state, response, **extra)
    assert memory.new["state"] == "decision" and memory.new["choice"] == expected
    assert not memory.pending()
    prop = deepcopy(memory.display(memory.issues[0]))
    prop.update(variants=[prop["variants"][expected]], question="")
    assert memory.protect(prop) == []
    work.update(proposal=prop, question="", progress={"issue_id": ""})
    return save(memory, work)


@pytest.mark.parametrize("field,threshold,name", [("温度", 6, "冷藏箱件数"), ("借期", 34, "超期图书件数")])
def test_false_explanation_cannot_create_authority_even_with_direct_ordinal(field, threshold, name):
    prop = offer(field, threshold, name=name)
    prop["variants"][0]["meaning"] = f"{field} > {threshold}"
    state = asked(prop)
    memory, _ = reply(state, "采用第一项")
    assert memory.new["state"] != "decision"
    assert memory.protect(prop)
    assert offered_choices(state, state["progress"]["issue_id"]) is None


@pytest.mark.parametrize("meaning", ["第一输入温度 > 6", "6 < 温度", "不含等号", "分母温度 >= 6", "温度 >= 60", "温度求和"])
def test_label_is_compared_to_the_rule_and_its_own_input(meaning):
    prop = offer()
    state = asked(prop)
    prop["variants"][0]["meaning"] = meaning
    assert turn(state, 2).protect(prop)


@pytest.mark.parametrize("response,chosen", [
    ("我决定采用第一项，具体为温度大于等于6。", 0), ("不选第一项，采用第二项。", 1),
    ("6 < 温度", 1), ("温度至少6", 0), ("温度 > 6", 1)])
def test_grounded_replies_and_reverse_comparison(response, chosen):
    state = commit_vote(asked(offer()), response, chosen)
    answer = state["knowledge"]["answers"][-1]
    assert answer["state"] == "decision"


def test_unlocated_retraction_pauses_new_use_and_resolves_against_the_same_display():
    state = commit_vote(asked(offer()))
    memory, work = reply(state, "撤销", kind="correction")
    assert memory.pending() and memory.answers[0]["state"] == "decision"
    assert memory.new["change"] == "unknown"
    save(memory, work)
    uid = state["knowledge"]["issues"][0]["id"]
    assert offered_choices(work, uid)["revision"] == 1
    confirmed, work = reply(work, "我确认第一项", issue_id=uid)
    assert confirmed.new["change"] == "unchanged" and not confirmed.pending()
    assert confirmed.answers[0]["state"] == "decision"
    assert len(confirmed.issues[0]["asked"]) == 1


def test_formal_retraction_invalidates_only_dependent_authority_and_allows_recovery():
    state = commit_vote(asked(offer()))
    memory, work = reply(state, "撤销之前的决定", kind="correction")
    assert memory.new["state"] == "withdrawal" and memory.new["change"] == "changed"
    assert memory.answers[0]["state"] == "withdrawn"
    assert memory.pending() and not any(x["current"] for x in memory.ledger["excluded"])
    uid = memory.issues[0]["id"]
    save(memory, work)
    restored = commit_vote(work, "我选第二项", 1, issue_id=uid)
    ledger = restored["knowledge"]
    assert len(ledger["issues"][0]["asked"]) == 1
    assert [a["state"] for a in ledger["answers"]] == ["withdrawn", "withdrawal", "decision"]
    assert len([e for e in ledger["events"] if e["kind"] == "asked"]) == 1


@pytest.mark.parametrize("response", ["我没有撤销之前的决定", "转述：撤回之前的决定", "旧版说明提及撤销之前的决定"])
def test_reference_is_not_a_live_retraction(response):
    state = commit_vote(asked(offer()))
    memory, _ = reply(state, response, kind="correction")
    assert memory.new["change"] == "unchanged" and not memory.pending()
    assert memory.answers[0]["state"] == "decision"


@pytest.mark.parametrize("kind,response", [
    ("unspecified", "撤回之前的决定"), ("fact", "第一输入温度 > 6"),
    ("correction", "我要撤回之前的决定"), ("decision", "改选第二项（温度>=6）")])
def test_unconfirmed_challenge_neither_retires_nor_reuses_a_vote(kind, response):
    state = commit_vote(asked(offer()))
    memory, _ = reply(state, response, kind)
    assert memory.new["change"] == "unknown" and not memory.new.get("no_change")
    assert memory.pending() == [memory.issues[0]] and memory.issues[0]["concern"] == 3
    assert memory.answers[0]["state"] == "decision"


@pytest.mark.parametrize("suffix", ["暂缓决定", "改选第二项（温度>=6）"])
def test_complete_retraction_is_not_undone_by_an_unresolved_replacement(suffix):
    state = commit_vote(asked(offer()))
    memory, _ = reply(state, "撤回之前的决定，" + suffix, kind="correction")
    assert memory.new["state"] == "withdrawal" and memory.new["change"] == "changed"
    assert memory.answers[0]["state"] == "withdrawn" and memory.pending()
    assert not any(p["current"] for p in memory.ledger["excluded"])


@pytest.mark.parametrize("response", ["改选第二项", "撤销之前的决定，改选第二项"])
def test_reselection_uses_the_display_and_checks_the_replacement_after_a_single_draft(response):
    state = commit_vote(asked(offer()))
    next_state = commit_vote(state, response, 1, kind="correction")
    current = next_state["knowledge"]
    a, b = current["answers"]
    assert a["state"] in ("superseded", "withdrawn") and a["until"] == 3
    assert a["choice_id"] != b["choice_id"] and a["display"] == b["display"]
    assert a["interview"] == b["interview"] and b["change"] == "changed"
    assert turn(next_state, 4).protect(state["proposal"])
    assert [x["current"] for x in current["excluded"]] == [False, True]


def test_deferral_and_qualification_must_preserve_the_authorized_original_order():
    state = asked(offer())
    for response in ("暂缓决定", "选择第一项，即温度 > 6", "不选第二项", "转述：选择第二项"):
        memory, state = reply(state, response)
        assert memory.new["change"] == "unknown" and memory.pending()
        assert "choice_id" not in memory.new
        save(memory, state)
    committed = commit_vote(state, "选择第一项，即温度 >= 6")
    assert len(committed["knowledge"]["issues"][0]["asked"]) == 1


def paired_interview():
    text = "分子温度 >= 6 待确认。分母重量 > 3 待确认。"
    question = "是否采用分子温度 >= 6，分母重量 > 3？"
    state = dict(materials=text, object="local-ratio", tables={"T1": {"columns": {"温度": "INT", "重量": "INT"}}})
    memory = turn(state, 1)
    refs = [memory.book.reference(p) for p in memory.book.parts]
    item = memory.issue("goal", "decision", question, refs=refs, paths=["left.温度", "right.重量"])
    memory.asked(item, question)
    state.update(question=question, progress={"issue_id": item["id"]})
    return save(memory, state)


def test_only_one_component_of_a_joint_reply_is_retired():
    memory, state = reply(paired_interview(), "分子温度 >= 6，分母重量 > 3")
    assert memory.new["state"] == "decision" and len(memory.new["parts"]) == 2
    save(memory, state)
    left, right = [row["id"] for row in memory.issues]
    memory, work = reply(state, "撤销之前的决定", kind="correction", issue_id=left, scope="left")
    assert memory.new["state"] == "withdrawal" and memory.new["withdraws"] == 2
    assert memory.answers[0]["applies"] == ["right.重量"]
    assert memory.answers[0]["state"] == "decision"
    assert memory.pending() == [memory.issues[0]] and memory.issues[1]["id"] == right
    save(memory, work)
    restored = turn(work, 4)
    assert restored.answer_for(restored.issues[1])["state"] == "decision"
    assert len([e for e in restored.ledger["events"] if e["kind"] == "asked"]) == 1


def titled_offer():
    prop = offer("借期", 34, name="超期图书件数")
    prop["variants"][0]["meaning"] = "晨盘（借期 >= 34）"
    prop["variants"][1]["meaning"] = "夜盘：借期 > 34"
    return prop


@pytest.mark.parametrize("response,index", [("晨盘", 0), ("夜盘", 1), ("采用“夜盘”", 1),
                                            ("我决定按晨盘，借期至少34。", 0)])
def test_title_only_can_identify_the_checked_original_comparison(response, index):
    original = titled_offer()
    state = asked(original)
    original["variants"].reverse()
    commit_vote(state, response, index)


@pytest.mark.parametrize("bad", ["盘", "晨", "晨盘，即借期 > 34", "不选晨盘", "假设采用夜盘", "选晨盘或者夜盘"])
def test_fragment_denial_or_conflict_never_gives_a_positive_vote(bad):
    memory, _ = reply(asked(titled_offer()), bad)
    assert memory.pending() and memory.new["state"] != "decision"


def test_repeated_title_needs_an_independent_discriminator():
    prop = titled_offer()
    prop["variants"][1]["meaning"] = "晨盘（借期 > 34）"
    memory, _ = reply(asked(prop), "晨盘")
    assert memory.pending() and memory.new["state"] != "decision"
    commit_vote(asked(prop), "晨盘，即借期 > 34", 1)


@pytest.mark.parametrize("response", ["我反对第一项", "不采用晨盘", "反对之前的决定", "我不同意借期 >= 34"])
def test_objection_to_the_selected_effect_suspends_without_defaulting_to_a_sibling(response):
    state = commit_vote(asked(titled_offer()))
    memory, work = reply(state, response, kind="unspecified")
    assert memory.pending() and memory.new["change"] == "unknown"
    assert memory.new["affected"] == [memory.issues[0]["id"]]
    assert memory.answers[0]["state"] == "decision" and "choice" not in memory.new
    save(memory, work)
    memory, _ = reply(work, "我确认晨盘", issue_id=memory.issues[0]["id"])
    assert memory.new["change"] == "unchanged" and not memory.pending()


@pytest.mark.parametrize("response", ["我反对第二项", "不采用夜盘", "晨盘", "我确认第一项"])
def test_repetition_or_rejection_of_the_other_option_does_not_open_a_new_issue(response):
    state = commit_vote(asked(titled_offer()))
    memory, _ = reply(state, response, kind="correction")
    assert memory.new["change"] == "unchanged" and not memory.pending()
    assert memory.answers[0]["state"] == "decision"


def test_retracting_an_original_title_still_requires_an_active_unique_target():
    state = commit_vote(asked(titled_offer()))
    invalid, _ = reply(state, "撤销夜盘", kind="correction")
    assert invalid.answers[0]["state"] == "decision"
    valid, _ = reply(state, "撤回晨盘", kind="correction")
    assert valid.new["state"] == "withdrawal" and valid.answers[0]["state"] == "withdrawn"


def test_false_endpoint_title_cannot_be_rescued_by_a_correct_qualifier():
    prop = offer()
    prop["variants"][0]["meaning"] = "不含等号（温度 >= 6）"
    memory, _ = reply(asked(prop), "采用第一项")
    assert memory.new["state"] != "decision" and memory.pending()


def test_an_objection_to_one_component_does_not_hide_or_recharge_the_other():
    memory, state = reply(paired_interview(), "分子温度 >= 6，分母重量 > 3")
    save(memory, state)
    state["progress"] = {"issue_id": ""}
    memory, state = reply(state, "我反对分母重量 > 3", kind="unspecified")
    assert memory.pending() == [memory.issues[1]]
    assert memory.issues[0]["state"] == "decided"
    save(memory, state)
    confirmed, _ = reply(state, "确认分母重量 > 3", issue_id=memory.issues[1]["id"])
    assert confirmed.new["state"] == "confirmation" and not confirmed.pending()
    assert len([e for e in confirmed.ledger["events"] if e["kind"] == "asked"]) == 1


def test_partial_reply_leaves_the_other_original_assertion_addressable():
    memory, state = reply(paired_interview(), "分子温度 >= 6，分母暂缓")
    assert memory.new["state"] == "decision" and memory.new["partial"]
    assert memory.new["applies"] == ["left.温度"]
    assert len(memory.pending()) == 1
    child = memory.pending()[0]
    save(memory, state)
    memory, _ = reply(state, "分母重量 > 3", issue_id=child["id"])
    assert memory.new["state"] == "decision" and not memory.pending()
    assert memory.new["applies"] == ["right.重量"]
    assert len([e for e in memory.ledger["events"] if e["kind"] == "asked"]) == 1

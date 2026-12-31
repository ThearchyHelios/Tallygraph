"""Displayed effects, alternative identity and provenance on unsigned studies."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent, learning_events
from tests.m6_interviews import draft, interview, predicate, single, variant, wire  # noqa: F401
from tests.test_tally_r7_decision_lifecycle import ratio, temperature


LEFT = "left.any[0].all[0]"


def atom(field, op, *values):
    return dict(field=field, op=op, values=list(values))


def offer(field="温度", threshold=6, *, name="冷藏箱件数"):
    variants = [variant(f"{field} {symbol} {threshold}", f"{field}限值", left=atom(field, op, threshold))
                for op, symbol in (("ge", ">="), ("gt", ">"))]
    return dict(draft(name, f"第一输入的{field}按哪个条件计入？", variants), unit="件")


async def presented(flow, plan, field="温度", limit=6):
    before = await flow.begin(f"{field}限值待确认。", plan, {field: [limit-1, limit, limit+1, limit+2]})
    before.charge(1)
    assert [r["inputs"]["left"]["support"] for r in before.results] == [3, 2]
    assert before.contrast(LEFT)["comparisons"][0]["inputs"]["left"]["removed"] == 1
    return before


def titled_offer():
    plan = offer("借期", 34, name="超期图书件数")
    plan["variants"][0]["meaning"] = "晨盘（借期 >= 34）"
    plan["variants"][1]["meaning"] = "夜盘：借期 > 34"
    return plan


async def titled(flow):
    return await presented(flow, titled_offer(), "借期", 34)


def claim_for(plan, index):
    v = plan["variants"][index]
    term = v["left"]["where"]
    return dict(kind="condition", slot="left."+term["field"], op=term["op"], values=term["values"], quote=v["quote"])


def grounded(plan, index):
    return dict(single(plan, index), grounding=dict(version=1, claims=[claim_for(plan, index)]))


async def proposal(flow, original, before, text, index, **fields):
    candidate = grounded(flow.plan, index)
    wrong = dict(candidate, variants=[flow.plan["variants"][1-index]])
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(before.state, wrong)
    after = await flow.answer(before, text, plan=candidate, **fields)
    after.offered_only(original, index)
    assert after.state["grounding"]["claims"][0]["op"] == ("ge", "gt")[index]
    assert after.events[0]["payload"]["mandate"] == original.state["mandate"]
    after.charge(1)
    return after


async def first_proposal(flow, *, named=False):
    before = await (titled(flow) if named else temperature(flow))
    first = await proposal(flow, before, before, "选择第一项", 0)
    return before, first


async def unresolved(flow, initial, previous, text, kind="correction"):
    after = await flow.answer(previous, text, kind=kind)
    assert after.contrast(LEFT)["question_id"] == initial.decisions[0]["question_id"]
    assert after.state["proposal"] == initial.state["proposal"]
    assert after.state["inquiry"]["stop"] == "already_asked"
    assert after.view["progress"]["effort"]["withdrawn"] == 0
    after.charge(1)
    return after


async def test_original_display_survives_draft_reordering_and_rejects_damaged_event(interview):
    first = await temperature(interview)
    plan = deepcopy(interview.plan)
    for v in plan["variants"]:
        v["meaning"] = "错误说明"
    plan["variants"].reverse()
    next_offer = await interview.answer(first, "重排草稿", plan=plan)
    assert [o["execution"] for o in next_offer.options] == [o["execution"] for o in reversed(first.options)]
    assert [o["index"] for o in first.options] == [0, 1]
    assert [o["label"] for o in first.options] == ["温度 >= 6", "温度 > 6"]
    assert [r["value"] for r in next_offer.results] == ["2", "3"]
    next_offer.charge(1)
    damaged = deepcopy(next_offer.events)
    damaged[0]["payload"]["mandate"]["original"]["variants"].reverse()
    with pytest.raises(ValueError, match="event"):
        learning_events.project(damaged)
    await interview.stale(next_offer, first)


async def test_readable_ratio_includes_common_scope_full_values_and_branch_relationship(interview):
    plan = offer("航程", 31, name="航运燃料分摊率")
    common = {"any": [atom("港区", "in", "A", "A，B", "旧港 "),
                      {"all": [atom("航线", "ne", "B"), atom("舱号", "present")]}]}
    for item in plan["variants"]:
        item["population"] = common
        item["left"].update(op="sum", field="燃料")
        item["right"] = dict(op="sum", field="里程", where=atom("取消", "is_null"))
    before = await interview.begin("航程限值和港区规则待确认。", plan, {
        "航程": [31, 32, 33, 34, 35], "港区": ["A", "A，B", "旧港 ", "外", "外"],
        "航线": ["B", "B", "B", "C", "B"], "舱号": ["1"]*5,
        "燃料": [1, 2, 3, 4, 5], "里程": [10, 20, 30, 40, 50], "取消": [None, None, None, None, "Y"]})
    assert [d["position"] for d in before.decisions] == [LEFT]
    for option in before.options:
        rule = option["execution"]
        assert rule["population"] == [[common["any"][0]], common["any"][1]["all"]]
        assert rule["right"] == dict(op="sum", field="里程", where=[[atom("取消", "is_null")]])
        assert rule["left"]["field"] == "燃料" and rule["left"]["op"] == "sum"
    assert [r["proof"]["population"] for r in before.results] == [4, 4]
    assert [r["inputs"]["left"]["value"] for r in before.results] == ["10", "9"]
    assert [r["inputs"]["right"]["value"] for r in before.results] == ["100", "100"]


async def test_same_atoms_different_logic_and_no_op_text_edits(interview):
    a, b = atom("温度", "lt", 2), atom("批次", "not_in", "D", "F")
    plan = offer()
    first, second = plan["variants"]
    first["left"]["where"] = {"all": [a, b]}
    second["left"]["where"] = {"any": [a, b]}
    before = await interview.begin("温度限值和批次。", plan, {"温度": [1, 1, 3, 3], "批次": ["A", "D", "A", "F"]})
    before.contrast("left.split[1]")
    assert [r["value"] for r in before.results] == ["1", "3"]
    permuted = deepcopy(plan)
    permuted["variants"][1]["left"]["where"] = {"all": [b, a]}
    after = await interview.answer(before, "次序调整", plan=permuted)
    item, = after.decisions
    assert (item["status"], item["reason"]) == ("eliminated", "tsm_permutation")
    assert after.results[0]["proof"]["membership"] == after.results[1]["proof"]["membership"]
    after.charge(1)


@pytest.mark.parametrize("field,threshold,name", [("温度", 6, "冷藏箱件数"), ("借期", 34, "超期图书件数")])
async def test_false_explanation_cannot_create_authority_even_with_direct_ordinal(interview, field, threshold, name):
    plan = offer(field, threshold, name=name)
    plan["variants"][0]["meaning"] = f"{field} > {threshold}"
    before = await presented(interview, plan, field, threshold)
    assert before.options[0]["label"] == before.options[1]["label"]
    assert before.options[0]["execution"] != before.options[1]["execution"]
    await unresolved(interview, before, before, "采用第一项", "decision")


@pytest.mark.parametrize("meaning", ["第一输入温度 > 6", "6 < 温度", "不含等号", "分母温度 >= 6", "温度 >= 60", "温度求和"])
async def test_label_is_compared_to_the_rule_and_its_own_input(interview, meaning):
    plan = offer()
    plan["variants"][0]["meaning"] = meaning
    before = await presented(interview, plan)
    assert before.options[0]["label"] == meaning
    assert before.options[0]["execution"]["left"]["where"] == [[atom("温度", "ge", 6)]]
    assert before.options[0]["execution"]["right"] is None
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(before.state, dict(grounded(plan, 1), variants=[plan["variants"][0]]))
    await unresolved(interview, before, before, "选择第一项", "decision")


@pytest.mark.parametrize("response,chosen", [
    ("我决定采用第一项，具体为温度大于等于6。", 0), ("不选第一项，采用第二项。", 1),
    ("6 < 温度", 1), ("温度至少6", 0), ("温度 > 6", 1)])
async def test_grounded_replies_and_reverse_comparison(interview, response, chosen):
    before = await temperature(interview)
    after = await proposal(interview, before, before, response, chosen)
    assert after.results[0]["value"] == ("3", "2")[chosen]


async def test_unlocated_retraction_pauses_new_use_and_resolves_against_the_same_display(interview):
    initial, prior = await first_proposal(interview)
    suspended = await unresolved(interview, initial, prior, "撤销")
    answer = await proposal(interview, initial, suspended, "我确认第一项", 0)
    assert answer.state["answers"][0] == prior.state["answers"][0]
    await interview.stale(answer, prior, "我确认第一项")


async def test_formal_retraction_invalidates_only_dependent_authority_and_allows_recovery(interview):
    initial, prior = await first_proposal(interview)
    held = await unresolved(interview, initial, prior, "撤销之前的决定")
    after = await proposal(interview, initial, held, "我选第二项", 1)
    assert after.results[0]["value"] != prior.results[0]["value"]
    assert [a["prior_head"] for a in after.state["answers"]] == [e["head"] for e in after.events[:-1]]
    assert after.view["progress"]["effort"]["restored"] == 0


@pytest.mark.parametrize("response", ["我没有撤销之前的决定", "转述：撤回之前的决定", "旧版说明提及撤销之前的决定"])
async def test_reference_is_not_a_live_retraction(interview, response):
    initial, prior = await first_proposal(interview)
    after = await proposal(interview, initial, prior, response, 0, kind="correction")
    assert after.state["answers"][0] == prior.state["answers"][0]
    assert after.view["progress"]["effort"]["withdrawn"] == 0


@pytest.mark.parametrize("kind,response", [
    ("unspecified", "撤回之前的决定"), ("fact", "第一输入温度 > 6"),
    ("correction", "我要撤回之前的决定"), ("decision", "改选第二项（温度>=6）")])
async def test_unconfirmed_challenge_neither_retires_nor_reuses_a_vote(interview, kind, response):
    initial, prior = await first_proposal(interview)
    after = await unresolved(interview, initial, prior, response, kind)
    assert after.state["answers"][0] == prior.state["answers"][0]
    assert after.state["answers"][1]["answer_kind"] == kind
    await interview.stale(after, prior, response, kind=kind)


@pytest.mark.parametrize("suffix", ["暂缓决定", "改选第二项（温度>=6）"])
async def test_complete_retraction_is_not_undone_by_an_unresolved_replacement(interview, suffix):
    initial, prior = await first_proposal(interview)
    text = "撤回之前的决定，" + suffix
    held = await unresolved(interview, initial, prior, text)
    assert held.view["progress"]["effort"]["restored"] == 0
    await interview.stale(held, prior, text, kind="correction")


@pytest.mark.parametrize("response", ["改选第二项", "撤销之前的决定，改选第二项"])
async def test_reselection_uses_the_display_and_checks_the_replacement_after_a_single_draft(interview, response):
    initial, prior = await first_proposal(interview)
    after = await proposal(interview, initial, prior, response, 1, kind="correction")
    assert after.results[0]["inputs"]["left"]["support"] == 2
    assert after.options[0]["execution"] != prior.options[0]["execution"]
    await interview.stale(after, prior, response, kind="correction")


async def test_deferral_and_qualification_must_preserve_the_authorized_original_order(interview):
    initial = current = await temperature(interview)
    for response in ("暂缓决定", "选择第一项，即温度 > 6", "不选第二项", "转述：选择第二项"):
        current = await unresolved(interview, initial, current, response, "decision")
    after = await proposal(interview, initial, current, "选择第一项，即温度 >= 6", 0)
    assert len(after.state["answers"]) == 5


async def test_only_one_component_of_a_joint_reply_is_retired(interview):
    before, prior = await ratio(interview)
    held = dict(single(interview.plan, 0), issues=interview.plan["issues"][:1])
    after = await interview.answer(prior, "撤销之前的决定", kind="correction", scope="left", plan=held)
    assert after.state["notices"] == before.state["notices"][:1]
    assert after.options[0]["execution"]["right"] == prior.options[0]["execution"]["right"]
    assert after.results[0]["inputs"]["right"] == prior.results[0]["inputs"]["right"]
    after.charge(1)


@pytest.mark.parametrize("response,index", [("晨盘", 0), ("夜盘", 1), ("采用“夜盘”", 1),
                                            ("我决定按晨盘，借期至少34。", 0)])
async def test_title_only_can_identify_the_checked_original_comparison(interview, response, index):
    before = await titled(interview)
    reversed_plan = dict(interview.plan, variants=interview.plan["variants"][::-1])
    after = await interview.answer(before, response, plan=reversed_plan)
    assert after.options[1-index]["execution"] == before.options[index]["execution"]
    assert after.options[1-index]["label"] == before.options[index]["label"]
    assert after.results[1-index]["inputs"]["left"] == before.results[index]["inputs"]["left"]
    after.charge(1)
    await interview.stale(after, before, response)


@pytest.mark.parametrize("bad", ["盘", "晨", "晨盘，即借期 > 34", "不选晨盘", "假设采用夜盘", "选晨盘或者夜盘"])
async def test_fragment_denial_or_conflict_never_gives_a_positive_vote(interview, bad):
    before = await titled(interview)
    await unresolved(interview, before, before, bad, "decision")


async def test_repeated_title_needs_an_independent_discriminator(interview):
    plan = titled_offer()
    plan["variants"][1]["meaning"] = "晨盘（借期 > 34）"
    initial = await presented(interview, plan, "借期", 34)
    pending = await unresolved(interview, initial, initial, "晨盘", "decision")
    current = await proposal(interview, initial, pending, "晨盘，即借期 > 34", 1)
    assert current.results[0]["value"] == "2"


@pytest.mark.parametrize("response", ["我反对第一项", "不采用晨盘", "反对之前的决定", "我不同意借期 >= 34"])
async def test_objection_to_the_selected_effect_suspends_without_defaulting_to_a_sibling(interview, response):
    initial, prior = await first_proposal(interview, named=True)
    held = await unresolved(interview, initial, prior, response, "unspecified")
    assert held.state["answers"][0] == prior.state["answers"][0]
    after = await proposal(interview, initial, held, "我确认晨盘", 0)
    assert after.options[0]["label"] == "晨盘（借期 >= 34）"


@pytest.mark.parametrize("response", ["我反对第二项", "不采用夜盘", "晨盘", "我确认第一项"])
async def test_repetition_or_rejection_of_the_other_option_does_not_open_a_new_issue(interview, response):
    initial, prior = await first_proposal(interview, named=True)
    after = await proposal(interview, initial, prior, response, 0, kind="correction")
    assert after.state["proposal"] == prior.state["proposal"] and not after.decisions


async def test_retracting_an_original_title_still_requires_an_active_unique_target(interview):
    initial, prior = await first_proposal(interview, named=True)
    wrong = await proposal(interview, initial, prior, "撤销夜盘", 0, kind="correction")
    held = await unresolved(interview, initial, wrong, "撤回晨盘")
    await interview.stale(held, prior, "撤回晨盘", kind="correction")


async def test_false_endpoint_title_cannot_be_rescued_by_a_correct_qualifier(interview):
    plan = offer()
    plan["variants"][0]["meaning"] = "不含等号（温度 >= 6）"
    first = await presented(interview, plan)
    later = await unresolved(interview, first, first, "采用第一项", "decision")
    assert later.options[0]["execution"]["left"]["where"] == [[atom("温度", "ge", 6)]]


async def test_an_objection_to_one_component_does_not_hide_or_recharge_the_other(interview):
    original, prior = await ratio(interview)
    right_pending = dict(single(interview.plan, 0), issues=interview.plan["issues"][1:])
    held = await interview.answer(prior, "我反对分母重量 > 3", kind="unspecified", plan=right_pending)
    assert held.state["notices"] == original.state["notices"][1:]
    assert held.results[0]["inputs"]["left"] == prior.results[0]["inputs"]["left"]
    current = await interview.answer(held, "确认分母重量 > 3", plan=dict(right_pending, issues=[]))
    current.offered_only(original, 0)
    current.charge(1)


async def test_partial_reply_leaves_the_other_original_assertion_addressable(interview):
    original, _ = await ratio_from_start(interview)
    partial = dict(single(interview.plan, 0), issues=interview.plan["issues"][1:])
    held = await interview.answer(original, "分子温度 >= 6，分母暂缓", plan=partial)
    assert held.state["notices"] == original.state["notices"][1:]
    current = await interview.answer(held, "分母重量 > 3", scope="right.重量", plan=dict(partial, issues=[]))
    current.offered_only(original, 0)
    assert current.state["answers"][1]["issue_id"] == held.offer["issue_id"]
    current.charge(1)


async def ratio_from_start(flow):
    left, right = "分子温度 >= 6 待确认", "分母重量 > 3 待确认"
    text = left+"。"+right+"。"
    notes = [dict(slot=slot, kind="decision", quote=quote) for slot, quote in (("left.温度", left), ("right.重量", right))]
    plan = draft("冷链重量达标率", "是否采用分子温度 >= 6，分母重量 > 3？",
                 [variant(op, text, left=predicate("温度", op, 6), right=predicate("重量", "gt", 3))
                  for op in ("ge", "gt")], issues=notes)
    first = await flow.begin(text, plan, {"温度": [5, 6, 7, 8], "重量": [2, 3, 4, 5]})
    first.contrast(LEFT)
    first.charge(1)
    return first, plan

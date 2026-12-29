"""Only a new, authorized action could affect the life of a signed choice.

Exercise the unsigned Host up to that boundary. No signed decision is created.
"""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent, learning_events
from tests.m6_interviews import draft, interview, issue, predicate, single, variant, wire  # noqa: F401
from tests.test_tally_r5_decision_compound import opened


async def temperature(flow):
    variants = [variant(f"温度 {symbol} 6", "温度限值", left=predicate("温度", op, 6))
                for op, symbol in (("ge", ">="), ("gt", ">"))]
    plan = draft("冷藏箱件数", "第一输入的温度按哪个条件计入？", variants)
    plan["unit"] = "件"
    for role in ("fact", "roster"):
        plan[role].update(keys=["编号"], day="日期")
    first = await flow.begin("温度限值待确认。", plan, {"温度": [5, 6, 7, 8]}, day="日期", key="编号")
    first.charge(1)
    assert [r["value"] for r in first.results] == ["3", "2"]
    assert first.contrast("left.any[0].all[0]")["comparisons"][0]["inputs"]["left"]["removed"] == 1
    return first


async def read_only(flow, current):
    original = deepcopy(current.events)
    recorded = len(flow.transport.requests)
    for _ in range(2):
        saved = await flow.reload(current.view)
        assert learning_events.project(saved.events)["current"] == current.state
        assert saved.state["inquiry"]["gaps"] == current.state["inquiry"]["gaps"]
        assert saved.events == current.events == original
    assert len(flow.transport.requests) == recorded
    current.charge(1)


@pytest.mark.parametrize("text", [
    "我反对第一输入改选第二项", "我不同意第一输入改选第二项", "我拒绝分子改选第二项",
    "第一输入反对改选第二项", "我不赞成第一输入改选第二项", "转述：第一输入改选第二项",
])
@pytest.mark.parametrize("existing", [False, True])
async def test_change_nested_under_objection_is_not_a_vote(interview, existing, text):
    initial = await temperature(interview)
    prior = initial
    proposed = interview.plan
    if existing:
        proposed = single(proposed, 0)
        prior = await interview.answer(initial, "选择第一项", plan=proposed)
        prior.offered_only(initial, 0)
    after = await interview.answer(prior, text, kind="correction" if existing else "decision", plan=proposed)
    assert after.state["proposal"] == prior.state["proposal"]
    assert after.state["answers"][-1]["response"] == text
    if existing:
        assert after.state["answers"][0] == prior.state["answers"][0]
        after.offered_only(initial, 0)
    else:
        assert after.contrast("left.any[0].all[0]")["question_id"] == initial.decisions[0]["question_id"]
        assert after.state["inquiry"]["stop"] == "already_asked"
    await read_only(interview, after)


@pytest.mark.parametrize("kind", ["correction", "decision"])
@pytest.mark.parametrize("suffix,valid", [
    ("我改选第二项", True), ("改选第二项，即温度 > 6", True),
    ("改选第二项，即温度 >= 6", False), ("第二项", False), ("我改选第一项", False),
])
async def test_only_a_separate_compatible_positive_act_can_replace_a_vote(interview, kind, suffix, valid):
    initial = await temperature(interview)
    prior = await interview.answer(initial, "选择第一项", plan=single(interview.plan, 0))
    text = "我反对第一项，" + suffix
    # The transport can suggest a different boundary. Its claim and execution
    # must identify the same predicate even when the speaker mentions both.
    index = int(valid)
    claim = dict(kind="condition", slot="left.温度", quote="温度限值", op=("ge", "gt")[index], values=[6])
    plan = dict(single(interview.plan, index), grounding=dict(version=1, claims=[claim]))
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(prior.state, dict(plan, variants=[interview.plan["variants"][1-index]]))
    after = await interview.answer(prior, text, kind=kind, issue_id="", plan=plan)
    after.offered_only(initial, index)
    assert after.state["answers"][0] == prior.state["answers"][0]
    assert after.events[0]["payload"]["mandate"]["original"] == initial.state["proposal"]
    assert (after.results[0]["inputs"]["left"]["members"] != prior.results[0]["inputs"]["left"]["members"]) == valid
    await interview.stale(after, initial, text, kind=kind)
    await read_only(interview, after)


async def ratio(flow):
    left, right = "分子温度 >= 6 待确认", "分母重量 > 3 待确认"
    question = "是否采用分子温度 >= 6，分母重量 > 3？"
    variants = [variant(f"入库比率 {a}/{b}", left+"。"+right, left=predicate("温度", a, 6),
                        right=predicate("重量", b, 3)) for a in ("ge", "gt") for b in ("gt", "ge")]
    plan = draft("冷链重量达标率", question, variants,
                 issues=[issue("left.温度", left, question), issue("right.重量", right, question)])
    before = await flow.begin(left+"。"+right+"。", plan, {"温度": [5, 6, 7, 8], "重量": [2, 3, 4, 5]})
    for role in ("left", "right"):
        pairs = before.contrast(role+".any[0].all[0]")["comparisons"]
        assert len(pairs) == 2 and all(row["changes"]["eligibility"] == 1 for row in pairs)
    prior = await flow.answer(before, "分子温度 >= 6，分母重量 > 3", plan=dict(single(plan, 0), issues=[]))
    prior.offered_only(before, 0)
    assert prior.results[0]["inputs"]["left"]["support"] == 3
    assert prior.results[0]["inputs"]["right"]["support"] == 2
    prior.charge(1)
    return before, prior


@pytest.mark.parametrize("index,statement", [(0, "分子温度 >= 6"), (1, "分母重量 > 3")])
async def test_a_withdrawn_component_requires_an_explicit_new_act_on_the_same_claim(interview, index, statement):
    first, prior = await ratio(interview)
    note = interview.plan["issues"][index]
    held = dict(single(interview.plan, 0), issues=[note])
    current = await interview.answer(prior, "我撤回之前的决定", scope=note["slot"], kind="correction", plan=held)
    assert current.state["notices"] == first.state["notices"][index:index+1]
    for text in ("是", "分子温度 >= 6" if index else "分母重量 > 3"):
        prior_step = current
        current = await interview.answer(current, text, plan=held)
        assert current.state["notices"] == prior_step.state["notices"]
        assert current.state["answers"][0] == prior.state["answers"][0]
        assert current.view["progress"]["effort"]["restored"] == 0
    again = await interview.answer(current, statement, scope=note["slot"], plan=dict(held, issues=[]))
    again.offered_only(first, 0)
    assert again.state["answers"][-1]["scope"] == note["slot"]
    assert again.view["progress"]["effort"]["restored"] == again.view["progress"]["effort"]["withdrawn"] == 0
    assert again.state["answers"][0]["revision"] == 2
    await read_only(interview, again)


async def test_two_independent_retractions_in_one_reply_preserve_both_objects(interview):
    first, prior = await ratio(interview)
    text = "分母撤回之前的决定；分子撤回之前的决定"
    after = await interview.answer(prior, text, kind="correction", issue_id="", plan=single(interview.plan, 0))
    assert [n["slot"] for n in after.state["notices"]] == ["left.温度", "right.重量"]
    assert after.state["notices"] == first.state["notices"]
    assert after.state["answers"][1]["response"].split("；") == ["分母撤回之前的决定", "分子撤回之前的决定"]
    assert after.state["answers"][1]["prior_head"] == prior.event["head"]
    assert after.view["progress"]["effort"]["withdrawn"] == 0
    assert len({g["id"] for g in after.state["inquiry"]["gaps"] if g["reason"] == "unverified_notice"}) == 2
    await read_only(interview, after)


async def test_same_column_different_exclusions_do_not_challenge_each_other(interview):
    first = await opened(interview, both=True)
    both = dict(single(interview.plan, 0), issues=[])
    prior = await interview.answer(first, "分子排除 mark=R；分子排除 mark=S", plan=both)
    after = await interview.answer(prior, "我确认分子排除 mark=R", issue_id="", plan=both)
    after.offered_only(first, 0)
    assert after.state["answers"][0] == prior.state["answers"][0]
    assert after.options[0]["execution"]["left"]["where"] == [[predicate("mark", "ne", x) for x in "RS"]]
    assert after.options[0]["items"] == prior.options[0]["items"]
    await read_only(interview, after)


async def test_separately_recorded_component_retracts_under_the_only_actual_interview(interview):
    initial = await opened(interview, both=False)
    both = dict(single(interview.plan, 0), issues=[])
    prior = await interview.answer(initial, "分子排除 mark=R；分子排除 mark=S", plan=both)
    partial = dict(single(interview.plan, 1), issues=interview.plan["issues"][1:])
    held = await interview.answer(prior, "我撤回原决定", kind="correction", scope="left.mark", plan=partial)
    held.offered_only(initial, 1)
    assert held.state["notices"] == initial.state["notices"][1:]
    after = await interview.answer(held, "分子排除 mark=S", scope="left.mark", plan=both)
    after.offered_only(initial, 0)
    assert after.state["answers"][0]["revision"] == 2 and after.state["answers"][-1]["revision"] == 4
    assert held.options[0]["execution"]["left"]["where"][0][0] == after.options[0]["execution"]["left"]["where"][0][0]
    await read_only(interview, after)


async def test_rejecting_a_filter_does_not_confirm_any_other_filter(interview):
    first = await opened(interview, both=False)
    proposed = dict(single(interview.plan, 3), issues=interview.plan["issues"])
    prior = await interview.answer(first, "否", plan=proposed)
    after = await interview.answer(prior, "我确认分子排除 mark=S", plan=proposed)
    assert prior.state["answers"][0]["response"] == "否"
    assert after.state["answers"][0] == prior.state["answers"][0]
    assert after.state["notices"] == first.state["notices"]
    assert after.results[0]["inputs"]["left"]["support"] == 4
    await interview.stale(after, first, "我确认分子排除 mark=S")
    await read_only(interview, after)

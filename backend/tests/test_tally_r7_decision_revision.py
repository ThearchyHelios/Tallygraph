"""Typed boundaries, independent source addresses and live offer versions."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent
from tests.m6_interviews import draft, interview, issue, single, variant, wire  # noqa: F401
from tests.test_tally_r6_decision import LEFT, atom, first_proposal, grounded, offer, proposal


async def test_display_projects_the_asked_effect_only_and_keeps_the_full_calculation(interview):
    # The original pair differs at two positions. Cross both cells before
    # asking about just the first input, keeping the other issue explicit.
    variants = [variant("两项核对", "温度限值", left=atom("温度", op, 6), right=atom("编号", "eq", key))
                for op, key in (("ge", "A"), ("gt", "B"), ("ge", "B"), ("gt", "A"))]
    plan = draft("冷藏箱占比", "第一输入的温度按哪个条件计入？", variants,
                 issues=[issue("right.编号", "分母编号", "分母编号如何处理？")])
    first = await interview.begin("温度限值、分母编号待确认。", plan, {"温度": [5, 6, 7, 8], "编号": ["A", "B", "A", "B"]})
    assert LEFT in first.state["question"] and "right.any" not in first.state["question"]
    assert first.options[1]["execution"]["right"]["where"] == [[atom("编号", "eq", "B")]]
    assert len(first.contrast(LEFT)["comparisons"]) == len(first.contrast("right.any[0].all[0]")["comparisons"]) == 2
    after = await interview.answer(first, "我选择第二项", scope="left.温度", plan=single(plan, 1))
    after.offered_only(first, 1)
    assert [n["slot"] for n in after.state["notices"]] == ["right.编号"]
    assert any(g["position"] == "notices[0]" for g in after.state["inquiry"]["gaps"])
    after.charge(1)


async def test_reordered_offer_cannot_join_two_distinct_business_questions_at_one_position(interview):
    lines = ["入库温度待确认", "配货温度待确认"]
    plan = offer()
    plan["issues"] = [issue("left.温度", line, line[:2]+"温度如何计入？") for line in lines]
    for v in plan["variants"]:
        v["quote"] = lines[0]
    plan["question"] = "入库温度如何计入？"
    first = await interview.begin("。".join(lines)+"。", plan, {"温度": [5, 6, 7, 8]})
    changed = dict(plan, variants=plan["variants"][::-1], question="入库温度按哪项？")
    after = await interview.answer(first, "改写入库问题", plan=changed)
    assert after.contrast(LEFT)["question_id"] == first.decisions[0]["question_id"]
    assert [n["quote"] for n in after.state["notices"]] == lines
    assert [n["slot"] for n in after.state["notices"]] == ["left.温度"]*2
    assert len({g["id"] for g in after.state["inquiry"]["gaps"] if g["reason"] == "unverified_notice"}) == 2
    assert after.state["locations"] == first.state["locations"]
    after.charge(1)


async def test_a_false_numbered_explanation_in_the_actual_interview_has_no_authority(interview):
    plan = offer()
    question = "第一项：温度 > 6，第二项：温度 >= 6。"
    first = await interview.begin("温度限值待确认。", dict(plan, question=question), {"温度": [5, 6, 7, 8]})
    assert first.state["proposal"]["question"] == question
    assert first.view["question"] != question and LEFT in first.view["question"]
    assert [v["execution"]["left"]["where"][0][0]["op"] for v in first.options] == ["ge", "gt"]
    amended = await interview.answer(first, "第一项", plan=plan)
    assert amended.state["proposal"]["question"] == plan["question"]
    assert amended.contrast(LEFT)["id"] == first.decisions[0]["id"]
    assert amended.offer["receipt"]["revision"] == 2
    result = await interview.answer(amended, "选择第一项", plan=grounded(plan, 0))
    result.offered_only(first, 0)
    result.charge(1)


async def test_direct_answer_without_a_menu_still_binds_the_executed_condition(interview):
    plan = offer()
    question = "第一输入温度 >= 6 是否采用？"
    without_menu = dict(single(plan, 0), issues=[issue("left.温度", "温度限值", question)])
    first = await interview.begin("温度限值待确认。", without_menu, {"温度": [5, 6, 7, 8]})
    assert not first.decisions and not first.state["interview_open"]
    assert [n["question"] for n in first.state["notices"]] == [question]
    chosen = grounded(plan, 0)
    other = dict(chosen, variants=[plan["variants"][1]])
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(first.state, other)
    after = await interview.answer(first, "第一输入温度 >= 6", plan=chosen)
    after.offered_only(first, 0)
    after.charge(0)


@pytest.mark.parametrize("op,index", [(">=", 0), (">", 1)])
async def test_an_explicit_correction_matching_the_display_keeps_its_identity(interview, op, index):
    original, first = await first_proposal(interview)
    after = await proposal(interview, original, first, f"第一输入温度 {op} 6", index, kind="correction")
    assert (after.options[0]["items"] == first.options[0]["items"]) == (index == 0)
    assert after.events[0]["payload"]["mandate"]["version"] == original.offer["version"]
    assert after.state["answers"][0]["revision"] == 2
    assert after.state["answers"][1]["prior_head"] == first.event["head"]


async def test_an_upper_endpoint_cannot_silently_retire_the_confirmed_lower_endpoint(interview):
    plan = offer()
    first = await interview.begin("温度限值待确认。上限 8。", plan, {"温度": [5, 6, 7, 8, 9]})
    prior = await proposal(interview, first, first, "选择第一项", 0)
    revised = deepcopy(grounded(plan, 0))
    terms = revised["variants"][0]["left"]
    terms["where"] = {"all": [terms["where"], atom("温度", "le", 8)]}
    after = await interview.answer(prior, "第一输入温度 <= 8", kind="correction", plan=revised)
    assert after.results[0]["value"] == "3" and prior.results[0]["value"] == "4"
    lower = next(item for item in prior.options[0]["items"] if item["label"] == LEFT)
    assert lower in after.options[0]["items"]
    del terms["where"]["all"][0]
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(prior.state, revised)
    after.charge(1)


async def test_an_applied_correction_is_checked_against_the_new_predicate(interview):
    original, prior = await first_proposal(interview)
    corrected = grounded(dict(interview.plan, variants=offer(threshold=8)["variants"]), 0)
    wrong = dict(corrected, variants=single(interview.plan, 0)["variants"])
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(prior.state, wrong)
    current = await interview.answer(prior, "第一输入温度 >= 8", kind="correction", plan=corrected)
    assert current.results[0]["value"] == "1" and prior.results[0]["value"] == "3"
    assert current.options[0]["execution"]["left"]["where"] == [[atom("温度", "ge", 8)]]
    assert current.state["answers"][-1]["issue_id"] == prior.offer["issue_id"]
    later = await interview.answer(current, "我撤回原决定", kind="correction")
    assert later.state["proposal"] == original.state["proposal"]
    assert later.events[2] == current.event and later.events[1] == prior.event
    assert later.view["progress"]["effort"]["withdrawn"] == 0
    later.charge(1)

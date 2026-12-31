"""Exercise actual TSE membership and branch-local evidence."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent
from tests.m6_interviews import draft, interview, single, variant, wire  # noqa: F401
from tests.test_tally_r6_decision import atom, claim_for, grounded, offer, proposal
from tests.test_tally_r7_decision_lifecycle import temperature


@pytest.mark.parametrize("index", [0, 1])
async def test_an_extra_branch_cannot_bypass_a_required_endpoint(interview, index):
    initial = await temperature(interview)
    first = await proposal(interview, initial, initial, ("第一项", "第二项")[index], index)
    test = interview.plan["variants"][index]["left"]["where"]
    guard = atom("编号", "present")
    variants = [variant("入库统计", "温度限值", left={op: [guard, test]}) for op in ("all", "any")]
    plan = dict(interview.plan, variants=variants)
    compared = await interview.answer(first, "核对附加分支", plan=plan)
    assert [r["value"] for r in compared.results] == [("3", "2")[index], "4"]
    compared.contrast("left.split[1]")
    claim = dict(claim_for(interview.plan, index), branch=1)
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(first.state, dict(single(plan, 1), grounding=dict(version=1, claims=[claim])))
    restored = dict(single(plan, 0), grounding=dict(version=1, claims=[claim]))
    restored["variants"][0]["left"]["where"] = {"all": [test, guard]}
    same = await interview.answer(compared, "核对相反次序", plan=restored)
    assert same.results[0]["proof"]["membership"] == first.results[0]["proof"]["membership"]
    assert compared.results[1]["proof"]["membership"] != first.results[0]["proof"]["membership"]


async def test_preserve_the_other_conditions_under_which_a_selection_applied(interview):
    test, a, b = atom("温度", "ge", 6), atom("编号", "eq", "A"), atom("编号", "eq", "B")
    rules = [variant("分区计数", "温度限值", left={"any": [{"all": [test, x]}, y]})
             for x, y in ((a, b), (b, a))]
    plan = draft("冷藏箱件数", "温度条件适用哪组编号？", rules)
    initial = await interview.begin("温度限值待确认。", plan, {"温度": [5, 6, 5, 6], "编号": ["A", "A", "B", "B"]})
    assert [r["value"] for r in initial.results] == ["3", "3"]
    assert initial.results[0]["inputs"]["left"]["members"] != initial.results[1]["inputs"]["left"]["members"]
    assert initial.state["trial"]["feedback"]["different"] == 2
    claim = dict(kind="condition", slot="left.编号", quote="温度限值", op="eq", values=["A"], branch=1)
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(initial.state, dict(single(plan, 1), grounding=dict(version=1, claims=[claim])))
    after = await interview.answer(initial, "选择第一项", plan=dict(single(plan, 0), grounding=dict(version=1, claims=[claim])))
    after.offered_only(initial, 0)


async def test_single_variant_description_cannot_borrow_a_fixed_denominator(interview):
    plan = offer()
    for v in plan["variants"]:
        v["right"] = dict(op="count", where=atom("温度", "gt", 6))
    before = await interview.begin("温度限值待确认。", plan, {"温度": [5, 6, 7, 8]})
    assert [r["inputs"]["right"]["support"] for r in before.results] == [2, 2]
    assert [r["inputs"]["left"]["support"] for r in before.results] == [3, 2]
    changed = deepcopy(single(plan, 0))
    changed["variants"][0]["meaning"] = "温度 > 6"
    claim = claim_for(plan, 1)
    changed["grounding"] = dict(version=1, claims=[claim])
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(before.state, changed)
    claim["slot"] = "right.温度"
    changed["variants"][0]["meaning"] = "分母温度 > 6"
    after = await interview.answer(before, "选择第一项", plan=changed)
    assert after.options[0]["execution"] == before.options[0]["execution"]
    assert after.state["grounding"]["claims"][0]["slot"] == "right.温度"
    assert after.results[0]["value"] == before.results[0]["value"]


async def test_original_order_and_words_are_not_mutable_through_a_returned_offer(interview):
    initial = await temperature(interview)
    saved = deepcopy(initial.view)
    initial.view["proposal"]["variants"].reverse()
    initial.options[1]["items"].clear()
    initial.options[0]["label"] = "替换说明"
    before = await interview.reload(saved)
    assert before.options[1]["items"] and before.options[0]["label"] == "温度 >= 6"
    after = await interview.answer(before, "选择第一项", plan=grounded(interview.plan, 0))
    after.offered_only(before, 0)
    assert after.events[0] == initial.event
    after.charge(1)

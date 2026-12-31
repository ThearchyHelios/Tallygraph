"""A condition uses a typed input position, independent of a prose ordinal."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent
from tests.m6_interviews import draft, interview, issue, predicate, single, variant, wire  # noqa: F401


DOMAINS = [("涂装件数", "finish", "matte", "gloss", "count"),
           ("潮汐流量", "reach", "inner", "outer", "sum")]


async def present(flow, domain, *, reverse=False, sibling=False):
    name, field, first, second, op = domain
    source = f"条件采用 {field}={first} 还是 {field}={second} 待定"
    other = "条件采用 lot=full 还是 lot=split 待定"
    materials = ("记录计数。" if op == "count" else "对 volume 求和。") + source + "。"
    notices = []
    if sibling:
        materials += other + "。"
        notices.append(issue("left.lot", other, "lot 的条件如何选择？"))
    variants = []
    for value in ((second, first) if reverse else (first, second)):
        item = variant(value+"类", source, left=predicate(field, "eq", value))
        if op == "sum":
            item["left"].update(op="sum", field="volume")
        variants.append(item)
    plan = draft(name, f"条件 {field} 采用哪种解释？", variants, issues=notices)
    before = await flow.begin(materials, plan, {
        field: [first, first, second, second], "volume": [3, 7, 6, 4], "lot": ["full", "split"] * 2})
    before.charge(1)
    assert before.view["progress"]["status"] == "interview"
    contrast, = before.contrast("left.any[0].all[0]")["comparisons"]
    assert contrast["changes"]["eligibility"] == 4 and not contrast["value"]
    assert [r["value"] for r in before.results] == (["2", "2"] if op == "count" else ["10", "10"])
    assert before.results[0]["inputs"]["left"]["members"] != before.results[1]["inputs"]["left"]["members"]
    assert len(before.state["notices"]) == int(sibling)
    return before


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,index", [
    ("第一输入采用第二项", 1),
    ("我选择第二项", 1),
    ("第一输入，我选第二项。", 1),
    ("第一输入我选择第二项。", 1),
    ("我选择第一输入的第二项。", 1),
    ("第一输入的 {f} 选第二项。", 1),
    ("第一输入条件采用第二项。", 1),
    ("我选第二项，用于第一输入。", 1),
    ("{f}：选择第一个。", 0),
    ("输入选第二项。", 1),
    ("第一输入采用第一项。", 0),
])
async def test_one_input_choice_survives_retrieval(interview, domain, reply, index):
    field = domain[1]
    before = await present(interview, domain)
    proposed = single(interview.plan, index)
    expected = domain[2+index]
    claim = dict(kind="condition", slot="left."+field, op="eq", values=[expected],
                 quote=proposed["variants"][0]["quote"], branch=1)
    proposed["grounding"] = dict(version=1, claims=[claim])
    after = await interview.answer(before, reply.format(f=field), plan=proposed)
    after.offered_only(before, index)
    assert after.state["grounding"]["claims"][0]["slot"] == "left."+field
    assert after.state["answers"][0]["issue_id"] == before.offer["issue_id"]
    assert after.results[0]["inputs"]["left"]["members"] != before.results[1-index]["inputs"]["left"]["members"]
    after.charge(1)
    assert (await interview.reload(after.view)).events == after.events


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,scope", [
    ("我选第二项", "right.{f}"), ("我选第二项", "population"), ("第一输入选第二项", "分母"),
    ("第一输入选第二项", "left.lot"), ("第二输入选择第一项", ""), ("总体选择第二项", ""),
    ("我反对第一输入选第二项", ""), ("第一输入不同意第二项", ""),
    ("第一输入，别人选择第二项", ""), ("第一输入采用第二项，第一输入采用第一项", ""),
    ("第一输入选择第二项，即 {f}={first}", ""), ("第一输入还是第二输入，选择第二项", ""),
    ("先讨论第一输入，第二项", ""), ("我选择第一输入的第二项吗？", ""),
    ("第一输入的 lot 选第二项", ""), ("第一输入", ""), ("第一输入暂缓，选择第二项", ""),
])
async def test_an_ordinal_needs_consent_and_an_unchanged_position(interview, domain, reply, scope):
    field = domain[1]
    before = await present(interview, domain)
    after = await interview.answer(before, reply.format(f=field, first=domain[2]), scope=scope.format(f=field))
    assert after.state["proposal"] == before.state["proposal"]
    assert after.contrast("left.any[0].all[0]")["question_id"] == before.decisions[0]["question_id"]
    assert after.state["inquiry"]["stop"] == "already_asked"
    after.charge(1)
    # A valid literal about this column cannot act as evidence for another input.
    wrong = dict(interview.plan, grounding=dict(version=1, claims=[dict(
        kind="condition", slot="right."+field, quote=interview.plan["variants"][0]["quote"],
        op="eq", values=[domain[2]], variant=1)]))
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(after.state, wrong)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("defer_first", [True, False])
async def test_one_question_one_contrast_with_another_item_deferred(interview, domain, reverse, defer_first):
    before = await present(interview, domain, reverse=reverse, sibling=True)
    first = f"第一输入 {domain[1]} 选第二项"
    held = "lot 的条件暂缓"
    text = "；".join([held, first] if defer_first else [first, held])
    changed = deepcopy(interview.plan)
    changed["variants"].reverse()
    after = await interview.answer(before, text, plan=changed)
    assert after.options[0]["items"] == before.options[1]["items"]
    assert after.options[1]["items"] == before.options[0]["items"]
    assert after.results[0]["inputs"]["left"]["members"] == before.results[1]["inputs"]["left"]["members"]
    assert [n["slot"] for n in after.state["notices"]] == ["left.lot"]
    assert [g["position"] for g in after.state["inquiry"]["gaps"]] == ["registration", "notices[0]"]
    assert after.state["answers"][0]["response"].split("；")[int(defer_first)] == first
    assert held not in after.state["materials"]
    after.charge(1)
    await interview.stale(after, before)

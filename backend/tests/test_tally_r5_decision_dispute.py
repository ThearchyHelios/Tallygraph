"""Paired contradictions remain scoped to the displayed source and execution."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.tally.host import active_learning, agent, learning_events
from tests.m6_interviews import draft, interview, issue, predicate, single, variant, wire  # noqa: F401


DISPUTES = [("港口靠泊", "dock", "pier", "quay"), ("乐器清点", "wood", "maple", "spruce")]
POP = "population.any[0].all[0]"


def declarations(domain, reverse=False, extra=""):
    name, field, a, b = domain
    lines = [f"总体限定 {field}={v}" for v in (a, b)]
    materials = "统计记录数。" + "。".join(lines) + "。" + extra
    variants = [variant(v, line, population=predicate(field, "eq", v))
                for v, line in zip((a, b), lines)]
    if reverse:
        variants.reverse()
    return materials, draft(name, f"总体按 {field} 的哪种解释执行？", variants)


def claims(plan):
    return [dict(kind="condition", slot="population."+v["population"]["field"],
                 op="eq", values=v["population"]["values"], quote=v["quote"], variant=i)
            for i, v in enumerate(plan["variants"], 1)]


async def disputed(flow, domain, *, reverse=False, cited=False, extra="", notices=()):
    materials, plan = declarations(domain, reverse, extra)
    if cited:
        plan["grounding"] = dict(version=1, claims=list(reversed(claims(plan))))
    plan["issues"] = list(notices)
    _, field, a, b = domain
    before = await flow.begin(materials, plan, {
        field: [a, b, "elsewhere", "unrelated", "unexpected", "different", a, b],
        "mark": ["N", "Y"] * 4})
    before.charge(1)
    pair, = before.contrast(POP)["comparisons"]
    assert pair["changes"]["population"] == 4 and not pair["value"]
    assert len(before.decisions) == 1 and len(set(map(tuple, before.state["locations"]))) == 2
    assert [v["label"] for v in before.options] == [v["meaning"] for v in plan["variants"]]
    assert before.state["question"] != plan["question"] and POP in before.state["question"]
    return before


@pytest.mark.parametrize("domain", DISPUTES)
@pytest.mark.parametrize("cited", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
async def test_dispute_and_its_contrast_are_one_interview(interview, domain, cited, reverse):
    before = await disputed(interview, domain, reverse=reverse, cited=cited)
    if cited:
        assert [c["variant"] for c in before.state["grounding"]["claims"]] == [2, 1]
    else:
        assert "grounding" not in before.state
    rephrased = deepcopy(interview.plan)
    rephrased.pop("grounding", None)
    rephrased["variants"].reverse()
    after = await interview.answer(before, "总体我选择第二项", plan=rephrased)
    after.charge(1)
    assert after.contrast(POP)["question_id"] == before.decisions[0]["question_id"]
    assert after.options[0]["execution"] == before.options[1]["execution"]
    assert after.state["locations"] == before.state["locations"][::-1]
    assert after.state["inquiry"]["stop"] == "already_asked"
    await interview.stale(after, before)


@pytest.mark.parametrize("domain", DISPUTES)
@pytest.mark.parametrize("other", ["one", "both", "position", "duplicate", "third", "independent"])
async def test_neither_the_slot_nor_a_shared_citation_can_merge_an_independent_issue(interview, domain, other):
    before = await disputed(interview, domain)
    changed = deepcopy(interview.plan)
    one, two = changed["variants"]
    if other == "position":
        for v in changed["variants"]:
            v["left"]["where"], v["population"] = v["population"], None
    elif other == "duplicate":
        changed["variants"] = [one, deepcopy(one), two]
        with pytest.raises(ValidationError, match="候选计算内容相同"):
            active_learning.candidate(before.state, changed)
        await interview.reload(before.view)
        return
    elif other == "third":
        changed["variants"].append(variant("第三种", one["quote"],
                                           population=predicate(domain[1], "eq", "unexpected")))
    else:
        two["population"]["values"] = ["unrelated"]
        if other in ("both", "independent"):
            one["population"]["values"] = ["elsewhere"]
    if other != "independent":
        changed["issues"] = [issue("population."+domain[1], v["quote"], "仍待核对")
                             for v in interview.plan["variants"]]
    next_issue = await interview.answer(before, "补充另一组对照", plan=changed)
    position = "left.any[0].all[0]" if other == "position" else POP
    assert next_issue.contrast(position)["id"] != before.decisions[0]["id"]
    assert next_issue.contrast(position)["question_id"] != before.decisions[0]["question_id"]
    next_issue.charge(2)
    assert len(next_issue.options) == (3 if other == "third" else 2)
    assert len(next_issue.state["notices"]) == (0 if other == "independent" else 2)


@pytest.mark.parametrize("domain", DISPUTES)
async def test_refusal_preserves_the_conflict_and_its_original_display(interview, domain):
    before = await disputed(interview, domain, cited=True)
    after = await interview.answer(before, "我不同意第一项")
    assert after.state["proposal"] == before.state["proposal"]
    assert after.state["locations"] == before.state["locations"]
    assert after.contrast(POP)["id"] == before.decisions[0]["id"]
    after.charge(1)
    corrupt = deepcopy(after.events)
    corrupt[0]["payload"]["mandate"]["positions"].reverse()
    with pytest.raises(ValueError, match="event"):
        learning_events.project(corrupt)
    assert (await interview.reload(after.view)).events == after.events


@pytest.mark.parametrize("domain", DISPUTES)
async def test_discovering_conflict_after_the_offer_keeps_only_the_matching_question(interview, domain):
    before = await disputed(interview, domain)
    unrelated = deepcopy(interview.plan)
    unrelated["variants"][0]["population"]["values"] = ["elsewhere"]
    late = dict(version=1, claims=claims(interview.plan))
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(before.state, dict(unrelated, grounding=late))
    discovered = await interview.answer(before, "补充两处原文位置", plan=dict(interview.plan, grounding=late))
    assert discovered.contrast(POP)["id"] == before.decisions[0]["id"]
    assert len(discovered.state["grounding"]["claims"]) == 2
    discovered.charge(1)


@pytest.mark.parametrize("domain", DISPUTES)
@pytest.mark.parametrize("kind", ["same", "other", "wrong_role", "one_ref", "unrelated_ref"])
async def test_display_does_not_lend_authority_to_unrelated_words_or_sources(interview, domain, kind):
    _, field, a, b = domain
    before = await disputed(interview, domain, extra="原文附录。")
    plan = deepcopy(interview.plan)
    refs = claims(plan)
    if kind in ("same", "other"):
        plan["question"] = f"总体以 {field}={a} 还是 {field}={b if kind == 'same' else 'wrong'} 为准？"
        if kind == "other":
            refs[1]["values"] = ["wrong"]
    elif kind == "wrong_role":
        plan["question"] = f"第二输入使用 {field} 的哪种口径？"
        refs[1]["slot"] = "right."+field
    elif kind == "one_ref":
        refs = refs[:1]
    elif kind == "unrelated_ref":
        refs[0]["quote"] = "原文附录"
    plan["grounding"] = dict(version=1, claims=refs)
    if kind in ("other", "wrong_role"):
        with pytest.raises(agent.Repair, match="引文声明"):
            active_learning.candidate(before.state, plan)
        plan.pop("grounding")
    after = await interview.answer(before, plan["question"], plan=plan)
    after.charge(1)
    assert after.state["locations"] == before.state["locations"]
    assert after.contrast(POP)["question_id"] == before.decisions[0]["question_id"]
    if kind == "same":
        assert [c["quote"] for c in after.state["grounding"]["claims"]] == [
            v["quote"] for v in after.state["proposal"]["variants"]]
    elif kind == "one_ref":
        assert [c["variant"] for c in after.state["grounding"]["claims"]] == [1]
    elif kind == "unrelated_ref":
        assert after.state["grounding"]["claims"][0]["quote"] != plan["variants"][0]["quote"]


@pytest.mark.parametrize("domain", DISPUTES)
async def test_shared_source_does_not_let_one_pair_settle_a_third_declaration(interview, domain):
    field = domain[1]
    third = f"总体限定 {field}=different"
    pair = [issue("population."+field, q, "与第三种声明冲突")
            for q in (f"总体限定 {field}={domain[2]}", third)]
    before = await disputed(interview, domain, extra=third+"。", notices=pair)
    after = await interview.answer(before, "选择第一项", plan=single(interview.plan, 0))
    after.offered_only(before, 0)
    assert [n["quote"] for n in after.state["notices"]] == [n["quote"] for n in pair]
    gaps = [g for g in after.state["inquiry"]["gaps"] if g["reason"] == "unverified_notice"]
    assert len({g["id"] for g in gaps}) == 2
    assert [g["position"] for g in gaps] == ["notices[0]", "notices[1]"]
    after.charge(1)

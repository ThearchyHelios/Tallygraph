"""Compound questions retain separate positions even with one common quote."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent
from tests.m6_interviews import draft, interview, issue, predicate, single, variant, wire  # noqa: F401


def compound(*, both=False):
    lines = ["分子是否排除 mark=R 待定", "分子是否排除 mark=S 待定"]
    questions = [line.removesuffix(" 待定") for line in lines]
    question = "，".join(questions)+"？" if both else questions[0]+"？"
    notes = [issue("left.mark", line, question if both else q+"？") for line, q in zip(lines, questions)]
    # Cross the two conditions without shifting the second occurrence to the first
    # position when R is absent. All synthetic marks are present.
    variants = []
    for marks in ("RS", "R", "S", ""):
        terms = [predicate("mark", "ne", m) if m in marks else dict(field="mark", op="present", values=[])
                 for m in "RS"]
        variants.append(variant("排除"+(marks or "无"), "。".join(lines), left={"all": terms},
                                right=predicate("heat", "ge", 18)))
    return "。".join(lines)+"。分母 heat>=18。", draft("检修覆盖率", question, variants, issues=notes)


async def opened(flow, both=True):
    text, plan = compound(both=both)
    before = await flow.begin(text, plan, {"mark": ["R", "S", "Z", "A"], "heat": [18, 19, 20, 21]})
    before.charge(1)
    assert len(before.decisions) == 2
    for i in (0, 1):
        item = before.contrast(f"left.any[0].all[{i}]")
        assert len(item["comparisons"]) == 2
        assert all(c["changes"]["eligibility"] == 1 for c in item["comparisons"])
    assert len({d["id"] for d in before.decisions}) == 2
    assert [r["inputs"]["left"]["support"] for r in before.results] == [2, 3, 3, 4]
    assert len({n["question"] for n in before.state["notices"]}) == (1 if both else 2)
    return before


def partial(plan):
    return dict(single(plan, 1), issues=plan["issues"][1:])


@pytest.mark.parametrize("both", [True, False])
async def test_two_explicit_answers_are_independent_on_replay_and_withdrawal(interview, both):
    before = await opened(interview, both)
    both_terms = await interview.answer(before, "分子排除 mark=R；分子排除 mark=S。", plan=single(interview.plan, 0))
    both_terms.offered_only(before, 0)
    changed = await interview.answer(both_terms, "撤回原决定", kind="correction", plan=single(interview.plan, 2))
    changed.offered_only(before, 2)
    assert changed.view["progress"]["effort"]["withdrawn"] == 0
    assert changed.state["notices"] == before.state["notices"]
    assert changed.options[0]["execution"]["left"]["where"][0][1] == predicate("mark", "ne", "S")
    assert changed.results[0]["inputs"]["left"]["members"] != before.results[1]["inputs"]["left"]["members"]
    assert (await interview.reload(changed.view)).events == changed.events
    changed.charge(1)


@pytest.mark.parametrize("other", ["分子排除 mark=S 暂缓", "我反对分子排除 mark=S", "分子排除 mark=S 仅本期"])
async def test_partial_scope_is_not_smeared_across_a_reply(interview, other):
    before = await opened(interview)
    after = await interview.answer(before, "分子排除 mark=R；"+other, plan=partial(interview.plan))
    after.offered_only(before, 1)
    assert after.state["notices"] == before.state["notices"][1:]
    assert after.state["notices"][0]["quote"] == "分子是否排除 mark=S 待定"
    assert [g["position"] for g in after.state["inquiry"]["gaps"]] == [
        "registration", "notices[0]", "alternatives"]
    assert after.state["inquiry"]["gaps"][-1]["reason"] == "missing_contrast"
    assert after.state["answers"][0]["response"].split("；")[1] == other
    assert other not in after.state["materials"]
    after.charge(1)


async def test_boundaries_with_the_same_quote_keep_independent_ids_across_rephrasing(interview):
    text = "分母 heat 的下限与上限是否包含端点待定。"
    def bounds(lo, hi):
        return variant(lo+hi, text, right={"all": [predicate("heat", lo, 27), predicate("heat", hi, 34)]})
    low = draft("机器利用率", "分母 heat 的下限是否包含端点？", [bounds("ge", "le"), bounds("gt", "le")])
    before = await interview.begin(text, low, {"heat": [26, 27, 30, 34, 35]})
    again = await interview.answer(before, "换个问法", plan=dict(low, question="分母 heat 恰好在下界时要计入吗？"))
    assert again.contrast("right.any[0].all[0]")["question_id"] == before.decisions[0]["question_id"]
    assert again.state["inquiry"]["stop"] == "already_asked"
    again.charge(1)
    high = dict(low, question="分母 heat 恰好在上界时要计入吗？", variants=[bounds("ge", "le"), bounds("ge", "lt")])
    upper = await interview.answer(again, "另问上限", plan=high)
    assert upper.contrast("right.any[0].all[1]")["id"] != before.decisions[0]["id"]
    assert upper.state["locations"] == before.state["locations"]
    upper.charge(2)
    await interview.stale(upper, before)


async def test_unanswered_portion_of_compound_interview_accepts_a_later_explicit_reply_without_rebilling(interview):
    before = await opened(interview)
    held = await interview.answer(before, "分子排除 mark=R；分子排除 mark=S 暂缓。", plan=partial(interview.plan))
    ambiguous = await interview.answer(held, "是", plan=partial(interview.plan))
    assert ambiguous.state["notices"] == held.state["notices"] == before.state["notices"][1:]
    ambiguous.charge(1)
    after = await interview.answer(ambiguous, "分子排除 mark=S", plan=single(interview.plan, 0))
    after.offered_only(before, 0)
    assert after.view["progress"]["effort"]["supplements"] == 3
    assert [a["issue_id"] for a in after.state["answers"]] == [
        x.offer["issue_id"] for x in (before, held, ambiguous)]
    after.charge(1)


@pytest.mark.parametrize("same_question", [True, False])
async def test_an_optional_condition_can_be_removed_on_withdrawal_only_at_its_own_position(interview, same_question):
    before = await opened(interview, same_question)
    first = await interview.answer(before, "分子排除 mark=S，分子排除 mark=R。", plan=single(interview.plan, 0))
    proposed = single(interview.plan, 2)
    claim = dict(kind="condition", slot="left.mark", op="ne", values=["S"], quote=proposed["issues"][1]["quote"])
    proposed = dict(proposed, grounding=dict(version=1, claims=[claim]))
    for wrong in ("R", "Z"):
        misplaced = deepcopy(proposed)
        misplaced["variants"][0]["left"]["where"]["all"][1]["values"] = [wrong]
        with pytest.raises(agent.Repair, match="引文声明"):
            active_learning.candidate(first.state, misplaced)
    after = await interview.answer(first, "撤回原决定。", kind="correction", plan=proposed)
    after.offered_only(before, 2)
    assert first.results[0]["inputs"]["left"]["support"] + 1 == after.results[0]["inputs"]["left"]["support"]
    assert first.results[0]["inputs"]["right"] == after.results[0]["inputs"]["right"]
    assert first.options[0]["execution"]["left"]["where"][0][1] == after.options[0]["execution"]["left"]["where"][0][1]
    after.charge(1)


@pytest.mark.parametrize("field,other", [("days", 14), ("heat", 31)])
async def test_distinct_roles_and_domains_in_one_explicit_answer(interview, field, other):
    questions = ["分子是否排除 band=Q", f"分母是否排除 {field}={other}"]
    notices = [issue(s, q, q+"？") for s, q in zip(("left.band", "right."+field), questions)]
    variants = [variant(f"分子{x}分母{y}", " 待定。".join(questions),
                        left=predicate("band", x, "Q"), right=predicate(field, y, other))
                for x in ("ne", "eq") for y in ("ne", "eq")]
    plan = draft("借阅" if field == "days" else "机房", questions[0]+"？", variants, issues=notices)
    before = await interview.begin(" 待定。".join(questions)+" 待定。", plan, {
        "band": ["Q", "F", "Q", "F"], field: [other, other, other+1, other+1]})
    assert {d["position"] for d in before.decisions} == {"left.any[0].all[0]", "right.any[0].all[0]"}
    for role, sibling in (("left", "right"), ("right", "left")):
        for change in before.contrast(role+".any[0].all[0]")["comparisons"]:
            assert change["inputs"][role]["added"] == 2
            assert change["inputs"][sibling]["added"] == change["inputs"][sibling]["removed"] == 0
    text = f"分子排除 band=Q，分母排除 {field}={other}。"
    both = await interview.answer(before, text, plan=single(plan, 0))
    both.offered_only(before, 0)
    scoped = await interview.answer(both, text, scope="left.band", plan=dict(single(plan, 0), issues=notices[1:]))
    assert scoped.state["answers"][-1]["scope"] == "left.band"
    assert [n["slot"] for n in scoped.state["notices"]] == ["right."+field]
    scoped.charge(1)


@pytest.mark.parametrize("field,low,high", [("heat", 27, 34), ("days", 12, 26)])
async def test_explaining_one_bound_of_a_range_keeps_the_independent_common_bound(interview, field, low, high):
    line = f"分母按 {field}>={low} 还是 {field}>{low} 待定"
    upper = f"分母 {field}<={high}"
    common = predicate(field, "le", high)
    variants = [variant(op, line, right={"all": [predicate(field, op, low), common]}) for op in ("ge", "gt")]
    plan = draft("占比", f"分母 {field} 是否含下界？", variants,
                 grounding=dict(version=1, claims=[dict(kind="condition", slot="right."+field,
                                                       quote=upper, op="le", values=[high])]))
    before = await interview.begin(f"单位 %。{line}。{upper}。", plan, {field: [low, low+1, high, high+1]})
    assert [r["inputs"]["right"]["support"] for r in before.results] == [3, 2]
    assert [d["position"] for d in before.decisions] == ["right.any[0].all[0]"]
    mutant = deepcopy(single(plan, 1))
    mutant["variants"][0]["right"]["where"]["all"].pop()
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(before.state, mutant)
    current = before
    for ordinal in ("我选择第二项，", ""):
        current = await interview.answer(current, ordinal+f"分母按 {field}>{low}", plan=single(plan, 1))
        current.offered_only(before, 1)
        assert current.options[0]["execution"]["right"]["where"] == [[predicate(field, "gt", low), common]]
        assert current.state["grounding"]["claims"][0]["quote"] == upper
        current.charge(1)

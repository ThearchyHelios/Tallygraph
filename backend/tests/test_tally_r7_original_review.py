"""Typed alternatives, source occurrence checks and measured branch effects."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.tally.host import active_learning, agent, learn_inventory, learning
from tests.m6_interviews import draft, interview, predicate, single, variant, wire  # noqa: F401


def eq(field, value):
    return predicate(field, "eq", value)


def condition(slot, quote, op, value, **coordinates):
    return dict(kind="condition", slot=slot, quote=quote, op=op, values=[value], **coordinates)


async def study(flow, lines, variants, *, question="", claims=(), aside=(), title=True):
    materials = "。".join((["统计记录数"] if title else []) + list(lines))+"。"
    plan = draft("记录数", question, variants, aside=list(aside))
    if claims:
        plan["grounding"] = dict(version=1, claims=list(claims))
    for role in ("fact", "roster"):
        plan[role]["keys"] = ["serial"]
    columns = {"grade": list("AABBCABC"), "zone": list("EWWEEWEE"), "weight": [5, 6, 8, 9, 11, 12, 14, 15]}
    return await flow.begin(materials, plan, columns, key="serial")


def thresholds(lines, *, left=None):
    return [variant(line, line, population=predicate("weight", op, v), left=left)
            for line, (op, v) in zip(lines, (("gt", 5), ("gt", 8), ("ge", 9)), strict=True)]


def conflicting(flow, saved, index, actual):
    variant_plan = single(flow.plan, index)
    variant_plan["grounding"] = dict(version=1, claims=[actual])
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(saved.state, variant_plan)


@pytest.mark.parametrize("lines", [
    ["总体只计 weight>5", "总体只计 weight>8", "总体改为 weight>=9"],
    ["总体只计 weight>5", "总体改为 weight>8", "总体改为 weight>=9"],
])
async def test_ambiguous_target_is_one_issue_not_one_per_clause(interview, lines):
    kept = "分子只计 zone=E"
    before = await study(interview, [lines[0], kept, *lines[1:]], thresholds(lines, left=eq("zone", "E")),
                         question="总体 weight 的下界采用哪一项？", claims=[condition("left.zone", kept, "eq", "E")])
    before.charge(1)
    contrast, = before.decisions
    assert contrast["position"] == "population.any[0].all[0]"
    assert len(contrast["alternatives"]) == 3
    assert [before.state["materials"][a:b] for a, b in before.state["locations"]] == lines
    assert [r["proof"]["population"] for r in before.results] == [7, 5, 5]
    assert all(o["execution"]["left"]["where"] == [[eq("zone", "E")]] for o in before.options)
    assert {p["status"] for p in contrast["comparisons"]} == {"same_observed", "different"}
    reread = await interview.reload(before.view)
    assert reread.decisions == before.decisions and reread.state["grounding"] == before.state["grounding"]
    reread.charge(1)


async def test_independent_unresolved_endpoints_share_a_field_but_not_an_issue(interview):
    lower = ["分子只计 weight>5", "分子改为 weight>8", "分子改为 weight>=9"]
    upper = ["分子只计 weight<15", "分子改为 weight<12", "分子改为 weight<=11"]
    low = [predicate("weight", op, v) for op, v in (("gt", 5), ("gt", 8), ("ge", 9))]
    high = [predicate("weight", op, v) for op, v in (("lt", 15), ("lt", 12), ("le", 11))]
    # Five variants are sufficient to measure both three-way contrasts at a
    # shared pivot. Missing cross-cells must stay visible as missing.
    alternatives, claims = [], []
    for index, (a, b) in enumerate(((0, 0), (1, 0), (2, 0), (0, 1), (0, 2)), 1):
        alternatives.append(variant(f"下界{a}上界{b}", lower[a], left={"all": [low[a], high[b]]}))
        for quote, test in ((lower[a], low[a]), (upper[b], high[b])):
            claims.append(condition("left.weight", quote, test["op"], test["values"][0], variant=index))
    before = await study(interview, lower+upper, alternatives, question="上下界怎样计入？", claims=claims)
    assert len({d["id"] for d in before.decisions}) == 2
    for i, interval in enumerate((lower, upper)):
        row = before.contrast(f"left.any[0].all[{i}]")
        assert len(row["comparisons"]) == 3 and row["missing"]
        assert {c["quote"] for c in before.state["grounding"]["claims"][i::2]} == set(interval)
    assert [r["inputs"]["left"]["support"] for r in before.results] == [6, 4, 4, 4, 4]
    before.charge(1)


@pytest.mark.parametrize("index", [0, 1])
async def test_active_pair_has_one_interview_and_only_the_selected_occurrence_survives(interview, index):
    lines = ["总体只计 grade=A", "总体只计 grade=B"]
    alternatives = [variant(code, line, population=eq("grade", code)) for line, code in zip(lines, "AB")]
    before = await study(interview, lines, alternatives, question="总体按 grade 的哪种解释执行？")
    item = before.contrast("population.any[0].all[0]")
    assert before.results[0]["proof"]["membership"] != before.results[1]["proof"]["membership"]
    claim = condition("population.grade", lines[index], "eq", "AB"[index],
                      start=before.state["locations"][index][0])
    conflicting(interview, before, 1-index, claim)
    chosen = dict(single(interview.plan, index), grounding=dict(version=1, claims=[claim]))
    after = await interview.answer(before, ["选择第一项。", "选择第二项。"][index], plan=chosen)
    after.offered_only(before, index)
    assert after.state["grounding"]["claims"][0]["quote"] == lines[index]
    reopened = await interview.answer(after, "撤回之前的决定", kind="correction")
    assert reopened.contrast("population.any[0].all[0]")["question_id"] == item["question_id"]
    assert reopened.state["locations"] == before.state["locations"]
    reopened.charge(1)
    await interview.stale(reopened, before)


async def test_independent_branches_survive_a_neighboring_replacement(interview):
    source = "分子只计 (grade=A 且 zone=E) 或 (grade=B 且 zone=W)"
    old, current = "分母只计 grade=A", "分母改为 grade=C"
    branches = [{"all": [eq("grade", x), eq("zone", y)]} for x, y in zip("AB", "EW")]
    claims = [condition("left."+t["field"], source, "eq", t["values"][0], branch=i)
              for i, group in enumerate(branches, 1) for t in group["all"]]
    claims.append(condition("right.grade", current, "eq", "C"))
    good = variant("按分支计数", source, left={"any": branches}, right=eq("grade", "C"))
    saved = await study(interview, [old, source, current], [good], claims=claims)
    assert [c["branch"] for c in saved.state["grounding"]["claims"][:-1]] == [1, 1, 2, 2]
    assert saved.results[0]["inputs"]["left"]["support"] == 2
    assert saved.results[0]["inputs"]["right"]["support"] == 2
    assert not saved.decisions
    for role in ("left", "right"):
        wrong = deepcopy(interview.plan)
        v = wrong["variants"][0]
        if role == "left":
            first, second = v["left"]["where"]["any"]
            first["all"][1], second["all"][1] = second["all"][1], first["all"][1]
        else:
            v["right"]["where"] = eq("grade", "A")
        with pytest.raises(agent.Repair, match="引文声明"):
            active_learning.candidate(saved.state, wrong)
    saved.charge(0)


async def test_reinstatement_needs_a_fresh_basis_and_leaves_the_old_reference_inactive(interview):
    old, changed, withdrawn, restored = ("分子只计 grade=A", "分子改为 grade=B",
                                          "撤回分子 grade=B", "重新确认分子 grade=B")
    initial = await study(interview, [old, changed], [variant("改动", changed, left=eq("grade", "B"))])

    async def separate_study(materials, plan):
        # New versions of the supplied text must not be spliced into an
        # earlier study's original. Keep the same two synthetic source pins.
        body = interview.body.model_copy(update={"materials": materials})
        interview.script(plan, new_original=True)
        async with interview.sessions() as session:
            view = await learning.begin(session, interview.actor, body)
        assert view["tables"] == initial.view["tables"]
        return await interview.reload(view)

    assert withdrawn not in initial.state["materials"] and restored not in initial.state["materials"]
    held = dict(interview.plan, unresolved=[withdrawn])
    pending = await separate_study(initial.state["materials"]+withdrawn+"。", held)
    assert any(g["reason"] == "unverified_issue" for g in pending.state["inquiry"]["gaps"])
    text = pending.state["materials"]+restored+"。"
    fresh = condition("left.grade", restored, "eq", "B", start=text.index(restored))
    proposed = dict(interview.plan, variants=[variant("重述", restored, left=eq("grade", "B"))],
                    grounding=dict(version=1, claims=[fresh]))
    with pytest.raises(agent.Repair, match="原文"):
        active_learning.candidate(pending.state, proposed)
    after = await separate_study(text, proposed)
    for stale in (old, changed, withdrawn):
        mixed = deepcopy(proposed)
        mixed["grounding"]["claims"][0]["start"] = text.index(stale)
        with pytest.raises(agent.Repair, match="原文"):
            active_learning.candidate(after.state, mixed)
    assert after.state["locations"] == [[text.index(restored), text.index(restored)+len(restored)]]
    assert after.state["locations"] != initial.state["locations"]
    assert after.results[0]["proof"]["membership"] == initial.results[0]["proof"]["membership"]
    assert after.view["progress"]["effort"]["restored"] == 0
    assert len({s.offer["issue_id"] for s in (initial, pending, after)}) == 3
    await interview.stale(after, initial, restored)


@pytest.mark.parametrize("prefix", ["", "现行", "现行规定"])
async def test_repeated_change_is_one_effect_across_currency_annotations(interview, prefix):
    old, first, repeat = prefix+"总体只计 weight>5", "总体改为 weight>=8", "总体改为 weight≥8"
    kept = "总体只计 weight<12"
    lower, upper = predicate("weight", "ge", 8), predicate("weight", "lt", 12)
    rule = variant("区间", first, population={"all": [lower, upper]})
    claims = [condition("population.weight", q, "ge", 8) for q in (first, repeat)]
    claims.append(condition("population.weight", kept, "lt", 12))
    saved = await study(interview, [first, old, kept, repeat], [rule], claims=claims)
    assert saved.options[0]["execution"]["population"] == [[lower, upper]]
    assert saved.results[0]["value"] == "3"
    assert [c["quote"] for c in saved.state["grounding"]["claims"]] == [first, repeat, kept]
    duplicated = dict(interview.plan, variants=[rule, dict(rule, quote=repeat)], question="同一条件？")
    with pytest.raises(ValidationError, match="候选计算内容相同"):
        active_learning.candidate(saved.state, duplicated)
    for changed in ([lower], [predicate("weight", "gt", 5), upper]):
        mutated = dict(interview.plan, variants=[dict(rule, population={"all": changed})])
        with pytest.raises(agent.Repair, match="引文声明"):
            active_learning.candidate(saved.state, mutated)
    saved.charge(0)


@pytest.mark.parametrize("aside", ["旧版分子改为 grade=B", "转述分子改为 grade=B", "假设分子改为 grade=B"])
async def test_background_cannot_contest_a_live_condition(interview, aside):
    old = "分子只计 grade=A"
    before = await study(interview, [aside, old], [variant("A", old, left=eq("grade", "A"))],
                         claims=[condition("left.grade", old, "eq", "A")],
                         aside=[dict(quote=aside, reason="背景说明")])
    assert before.state["suggestions"]["aside"][0]["quote"] == aside
    assert before.state["grounding"]["claims"][0]["quote"] == old
    assert before.options[0]["execution"]["left"]["where"] == [[eq("grade", "A")]]
    assert before.results[0]["value"] == "3"
    conflicting(interview, before, 0, condition("left.grade", aside, "eq", "B"))
    before.charge(0)


async def test_qualified_report_stays_a_reference_even_without_a_neighbor(interview):
    line = "转述分子改为 grade=B"
    before = await study(interview, [line], [variant("B", line, left=eq("grade", "B"))], title=False)
    assert before.state["materials"] == line+"。"
    assert before.state["locations"] == [[0, len(line)]]
    assert before.results[0]["value"] == "3"
    coverage = learn_inventory.audit(before.view["id"], before.state)
    assert coverage["semantic_coverage"] == "unknown" and coverage["partial"] == 1
    assert before.view["progress"]["verification"]["ready"] is False


@pytest.mark.parametrize("index", [0, 1, 2])
async def test_ambiguous_edit_resolved_once_against_actual_display(interview, index):
    lines = ["总体只计 weight>5", "总体改为 weight>8", "总体改为 weight>=9"]
    before = await study(interview, lines, thresholds(lines), question="总体按 weight 的哪种解释执行？")
    decision = before.contrast("population.any[0].all[0]")
    assert len({a["value"] for a in decision["alternatives"]}) == 3
    assert [r["value"] for r in before.results] == ["7", "5", "5"]
    atom = interview.plan["variants"][index]["population"]
    expected = condition("population.weight", lines[index], atom["op"], atom["values"][0],
                         start=before.state["locations"][index][0])
    conflicting(interview, before, (index+1) % 3, expected)
    offered = dict(single(interview.plan, index), grounding=dict(version=1, claims=[expected]))
    text = ["选择第一项。", "选择第二项。", "选择第三项。"][index]
    after = await interview.answer(before, text, plan=offered)
    after.offered_only(before, index)
    assert after.state["grounding"]["claims"][0]["quote"] == lines[index]
    assert (await interview.reload(after.view)).events[0] == before.event
    after.charge(1)
    await interview.stale(after, before, text)

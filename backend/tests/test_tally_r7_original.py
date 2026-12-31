"""Original occurrences and scoped corrections in measured, unsigned studies."""
from copy import deepcopy

import pytest

from tests.m6_evidence import coordinates, invalid, rejected, run
from tests.m6_interviews import interview, predicate, variant, wire  # noqa: F401
from tests.test_tally_r7_original_review import condition, eq, study


@pytest.mark.parametrize("old,live", [
    ("总体只计 weight>5，且 weight<12", "分母只计 weight>3"),
    ("独立核查 N 的 grade，必须非空", "分子只计 grade=A"),
])
async def test_whole_declaration_retires_with_its_dependents_only(interview, old, live):
    if "weight" in old:
        prior = variant(old, old, population={"all": [predicate("weight", "gt", 5), predicate("weight", "lt", 12)]})
        current = variant(live, live, right=predicate("weight", "gt", 3))
        claim = condition("right.weight", live, "gt", 3)
    else:
        prior = variant(old, old)
        current = variant(live, live, left=eq("grade", "A"))
        claim = condition("left.grade", live, "eq", "A")
    before = await study(interview, [old], [prior], title=False)
    inputs, original = coordinates(before, old)
    notice = "该规定已被撤销"
    plan = dict(interview.plan, variants=[current], grounding=dict(version=1, claims=[claim]),
                aside=[dict(quote=q, reason="原规定与撤销说明") for q in (old, notice)])
    after = await run(interview, before.state["materials"] + notice + "。" + live + "。", plan)
    assert after.state["grounding"]["claims"][0]["quote"] == live
    assert [a["quote"] for a in after.state["suggestions"]["aside"]] == [old, notice]
    assert after.results[0]["proof"]["population"] == 8
    if "weight" in old:
        assert before.results[0]["proof"]["population"] == 4
        assert after.results[0]["inputs"]["right"]["support"] == 8
    else:
        assert before.results[0]["value"] == "8" and after.results[0]["value"] == "3"
    for fragment in old.split("，"):
        coordinates(after, fragment)
    new_inputs, historical = coordinates(after, old)
    assert historical["position"] == original["position"] and historical["value"] == original["value"]
    rejected(new_inputs, historical, "source_changed", version=original["version"])
    assert inputs == coordinates(before, old)[0]


async def test_mixed_invalid_and_background_are_distinct(interview):
    text = "历史规则分子只计 grade=A，现行分子只计 grade=B。"
    history, current = text[:-1].split("，")
    saved = await study(interview, [text[:-1]], [variant("B", current, left=eq("grade", "B"))], title=False,
                        claims=[condition("left.grade", current, "eq", "B")],
                        aside=[dict(quote=history, reason="历史说明")])
    assert saved.state["materials"] == text and saved.results[0]["value"] == "3"
    assert saved.state["suggestions"]["aside"][0]["quote"] == history
    inputs, present = coordinates(saved, "grade=B")
    assert coordinates(saved, "grade=A")[1]["position"]["end"] < present["position"]["start"]
    rejected(inputs, present, "wrong_value", value="grade=A")
    for a, b in ((-1, 1), (1, 1), (False, 1), (1, None), (0, len(text) + 1)):
        rejected(inputs, present, "wrong_position", position=dict(start=a, end=b))


@pytest.mark.parametrize("old,edit,kept", [
    ("总体只计 weight>5", "总体改为 weight>=7", "总体只计 weight<12"),
    ("分子只计 grade=A", "分子改为 grade=B", "分母只计 grade=A"),
])
@pytest.mark.parametrize("reverse", [False, True])
async def test_complete_named_change_is_independent_of_order_and_of_another_scope(interview, old, edit, kept, reverse):
    rows = [old, kept, edit]
    if reverse:
        rows.reverse()
    if "weight" in old:
        lower, upper = predicate("weight", "ge", 7), predicate("weight", "lt", 12)
        rule = variant(edit, edit, population={"all": [lower, upper]})
        claims = [condition("population.weight", edit, "ge", 7), condition("population.weight", kept, "lt", 12)]
    else:
        rule = variant(edit, edit, left=eq("grade", "B"), right=eq("grade", "A"))
        claims = [condition("left.grade", edit, "eq", "B"), condition("right.grade", kept, "eq", "A")]
    saved = await study(interview, rows, [rule], claims=claims, title=False, aside=[dict(quote=old, reason="变更前的提议")])
    assert [c["quote"] for c in saved.state["grounding"]["claims"]] == [edit, kept]
    for line in rows:
        coordinates(saved, line)
    assert saved.state["locations"][0][0] == saved.state["materials"].index(edit)
    original = deepcopy(interview.plan)
    wrong = original["variants"][0]
    if "weight" in old:
        assert saved.results[0]["value"] == "3"
        wrong["population"]["all"][0] = predicate("weight", "gt", 5)
    else:
        a, b = (saved.results[0]["inputs"][s] for s in ("left", "right"))
        assert a["value"] == b["value"] == "3" and a["members"] != b["members"]
        wrong["left"]["where"] = eq("grade", "A")
    invalid(saved, original, message="引文声明")


@pytest.mark.parametrize("action", ["撤回", "反对"])
async def test_withdrawal_is_not_an_inverse_and_only_a_new_occurrence_can_restore(interview, action):
    old, keep = "分子只计 grade=A", "分母只计 grade=A"
    marker = "\n业务方补充或纠正（最新）："
    objection = action + "分子 grade=A"
    prefix = f"{old}。{keep}。"
    prior = await study(interview, [old, keep], [variant(old, old, left=eq("grade", "A"), right=eq("grade", "A"))],
                        claims=[condition("left.grade", old, "eq", "A"), condition("right.grade", keep, "eq", "A")],
                        title=False)
    text = prefix + marker + objection + "。"
    held = deepcopy(interview.plan)
    held["issues"] = [dict(kind="material", slot="left.grade", quote=objection)]
    pending = await run(interview, text, held)
    assert pending.state["notices"][0]["slot"] == "left.grade"
    assert pending.results == prior.results
    inputs, opposition = coordinates(pending, marker.strip() + objection)
    assert opposition["position"]["start"] == len(prefix) + 1
    positive = "重新确认分子 grade=A"
    latest = text + marker + positive + "。"
    plan = deepcopy(interview.plan)
    plan.pop("issues")
    plan["variants"][0]["quote"] = positive
    plan["grounding"]["claims"][0] = condition("left.grade", positive, "eq", "A", start=latest.index(positive))
    invalid(pending, plan, message="原文")
    fresh = await run(interview, latest, plan)
    assert fresh.state["locations"] == [[latest.index(positive), latest.index(positive)+len(positive)]]
    assert fresh.results[0]["inputs"]["right"] == pending.results[0]["inputs"]["right"]
    assert fresh.view["progress"]["effort"]["restored"] == 0
    assert coordinates(fresh, marker.strip() + objection)[1]["position"] == opposition["position"]
    rejected(inputs, opposition, "source_changed", version=coordinates(fresh, positive)[1]["version"])
    for stale in (old, objection):
        wrong = deepcopy(plan)
        wrong["grounding"]["claims"][0]["start"] = latest.index(stale)
        invalid(fresh, wrong, message="原文")


@pytest.mark.parametrize("aside", ["旧版分子改为 grade=B", "假设分子改为 grade=B", "有人建议分子改为 grade=B",
                                    "分母改为 grade=B", "没有撤回分子 grade=A", "转述分子改为 grade=B"])
async def test_no_implicit_waiver(interview, aside):
    old = "分子只计 grade=A"
    denominator = aside == "分母改为 grade=B"
    first = variant(old, old, left=eq("grade", "A"), right=eq("grade", "B") if denominator else None)
    claims = [condition("left.grade", old, "eq", "A")]
    if denominator:
        claims.append(condition("right.grade", aside, "eq", "B"))
    saved = await study(interview, [old, aside], [first], claims=claims, title=False,
                        aside=[] if denominator else [dict(quote=aside, reason="旁注")])
    assert saved.results[0]["inputs"]["left"]["value"] == "3"
    assert saved.options[0]["execution"]["left"]["where"] == [[eq("grade", "A")]]
    if denominator:
        assert saved.results[0]["inputs"]["right"]["members"] != saved.results[0]["inputs"]["left"]["members"]
    else:
        assert saved.state["suggestions"]["aside"][0]["quote"] == aside
    waived = deepcopy(interview.plan)
    waived["variants"][0]["left"]["where"] = None
    invalid(saved, waived, message="引文声明")
    saved.charge(0)


@pytest.mark.parametrize("edits", [
    ["总体只计 weight>5", "总体只计 weight>6", "总体改为 weight>=7"],
    ["总体只计 weight>5", "总体改为 weight>6", "总体改为 weight>=7"],
])
async def test_ambiguous_target_suspends_only_affected_scope(interview, edits):
    kept = "分子只计 zone=E"
    options = [variant(line, line, population=predicate("weight", op, n), left=eq("zone", "E"))
               for line, (op, n) in zip(edits, (("gt", 5), ("gt", 6), ("ge", 7)), strict=True)]
    saved = await study(interview, [*edits, kept], options, claims=[condition("left.zone", kept, "eq", "E")],
                        question="总体重量下界待核。", title=False)
    saved.charge(1)
    contrast = saved.contrast("population.any[0].all[0]")
    assert len(contrast["alternatives"]) == 3 and len(saved.decisions) == 1
    assert {row["status"] for row in contrast["comparisons"]} == {"different", "same_observed"}
    assert [r["proof"]["population"] for r in saved.results] == [7, 6, 6]
    assert all(option["execution"]["left"]["where"] == [[eq("zone", "E")]] for option in saved.options)
    assert [saved.state["materials"][a:b] for a, b in saved.state["locations"]] == edits


async def test_contrary_originals_can_be_compared_but_require_settlement(interview):
    left, right, kept = "总体只计 grade=A", "总体只计 grade=B", "分子只计 zone=E"
    options = [variant(line, line, population=eq("grade", value), left=eq("zone", "E"))
               for line, value in ((left, "A"), (right, "B"))]
    first = await study(interview, [left, kept, right], options, claims=[condition("left.zone", kept, "eq", "E")],
                        question="总体采用哪个等级？", title=False)
    before = first.contrast("population.any[0].all[0]")
    assert len(first.decisions) == 1 and len(before["alternatives"]) == 2
    assert [r["value"] for r in first.results] == ["1", "2"]
    assert [r["proof"]["population"] for r in first.results] == [3, 3]
    assert [first.state["materials"][a:b] for a, b in first.state["locations"]] == [left, right]
    pending = await interview.answer(first, "我撤回总体 grade=A。", kind="correction")
    assert pending.contrast("population.any[0].all[0]")["question_id"] == before["question_id"]
    assert pending.results == first.results and pending.state["locations"] == first.state["locations"]
    assert pending.state["answers"][-1]["kind"] == "supplement"
    pending.charge(1)
    marker = "\n业务方补充或纠正（最新）：我撤回总体 grade=A。"
    revised = await run(interview, first.state["materials"] + marker, interview.plan)
    assert revised.results == first.results and revised.state["locations"] == first.state["locations"]
    assert revised.offer["confirmed_option"] is None

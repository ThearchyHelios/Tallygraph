"""Original interview anchors, split answers and adjacent occurrences (F316–F322)."""
from copy import deepcopy

import pytest

from app.db.base import utcnow
from app.db.models import SourceSnapshot
from app.tally.contracts import Refusal
from app.tally.host import (
    active_learning, agent, learn_coverage, learn_inventory, learning, learning_events,
)
from tests.m6_interviews import draft, interview, issue, predicate, single, variant, wire  # noqa: F401
from tests.test_tally_r5_decision_dispute import POP, disputed


DOMAINS = [("纺织回收", "fiber", "linen", "hemp"), ("冰川调查", "ridge", "north", "south")]


async def initial_proposal(flow, domain, reverse=False):
    original = await disputed(flow, domain, reverse=reverse)
    prior = await flow.answer(original, "我选择第一项。", plan=single(flow.plan, 0))
    prior.offered_only(original, 0)
    prior.charge(1)
    return original, await flow.reload(prior.view)


async def expired(flow, before, text, scope):
    body = flow.request(before, text, kind="correction", scope=scope)
    async with flow.sessions() as session:
        snap = await session.get(SourceSnapshot, before.state["tables"]["T1"]["snapshot_id"])
        snap.retired_at = utcnow()
        await session.commit()
        with pytest.raises(Refusal) as failure:
            await learning.respond(session, flow.actor, before.view["id"], body)
        assert failure.value.code == "snapshot_expired"
    assert len(flow.transport.requests) == 2 * len(before.events)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("reply", [
    "我改选第二项。", "我改选第二项，即总体 {f}={b}。",
    "我改选第二项（总体 {f}={b}）。", "总体 {f} 改选第二项。", "我改选总体 {f}={b}。",
])
async def test_change_uses_original_interview_and_keeps_the_new_support(interview, domain, reverse, reply):
    original, first = await initial_proposal(interview, domain, reverse)
    path = "population."+domain[1]
    chosen = interview.plan["variants"][1]
    text = reply.format(f=domain[1], b=chosen["meaning"])
    claim = dict(kind="condition", slot=path, op="eq", values=[chosen["meaning"]], quote=chosen["quote"],
                 start=original.state["locations"][1][0])
    revised = dict(single(interview.plan, 1), grounding=dict(version=1, claims=[claim]))
    second = await interview.answer(first, text, kind="correction", scope=path, issue_id="", plan=revised)
    second.offered_only(original, 1)
    assert second.state["grounding"]["claims"][0]["start"] == original.state["locations"][1][0]
    assert first.state["locations"] != second.state["locations"]
    assert second.results[0]["proof"]["membership"] != first.results[0]["proof"]["membership"]
    assert second.events[0]["payload"]["mandate"]["issue_id"] == original.offer["issue_id"]
    assert second.state["answers"][-1]["prior_head"] == first.event["head"]
    second.charge(1)
    await interview.stale(second, first)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,scope", [
    ("我改选第二项，即总体 {f}={a}。", ""), ("我改选第二项，即分母 {f}={b}。", ""),
    ("我反对改选第二项。", ""), ("我改选第二项，暂不决定。", ""),
    ("总体 {f} 改选第二项。", "left.{f}"), ("我改选第二项，因为总体 {f}={a}。", ""),
    ("我改选第二项，即总体 {f}=missing。", ""), ("我改选第一项，改选第二项。", ""),
    ("别人改选第二项。", ""), ("我改选第二项。", "stale"),
])
async def test_unproved_change_never_revokes_the_previous_vote(interview, domain, reply, scope):
    original, prior = await initial_proposal(interview, domain)
    text = reply.format(f=domain[1], a=domain[2], b=domain[3])
    if scope == "stale":
        await expired(interview, prior, text, "")
        return
    after = await interview.answer(prior, text, kind="correction", scope=scope.format(f=domain[1]),
                                   issue_id="", plan=single(interview.plan, 0))
    after.offered_only(original, 0)
    assert after.state["answers"][0] == prior.state["answers"][0]
    assert after.state["locations"] == prior.state["locations"]
    assert after.view["progress"]["effort"]["withdrawn"] == 0
    after.charge(1)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("held_first", [True, False])
async def test_partial_vote_has_one_contiguous_basis_including_its_qualification(interview, domain, held_first):
    extra = "分子是否排除 mark=N 待定"
    original = await disputed(interview, domain, extra=extra+"。", notices=[issue("left.mark", extra, "如何排除？")])
    vote = f"我选择第二项，即总体 {domain[1]}={domain[3]}"
    held = "分子排除 mark=N 暂缓"
    text = "；".join([held, vote] if held_first else [vote, held])
    after = await interview.answer(original, text, plan=single(interview.plan, 1))
    after.offered_only(original, 1)
    assert original.contrast(POP)["status"] == "necessary"
    assert [n["slot"] for n in after.state["notices"]] == ["left.mark"]
    assert any(g["position"] == "notices[0]" for g in after.state["inquiry"]["gaps"])
    answer = after.state["answers"][0]
    inputs = learn_inventory._inputs(after.view["id"], after.state)
    span = text.index(vote)
    citation = dict(item_id=after.options[0]["id"], unit_id=next(
        u["id"] for u in learn_coverage.inventory(**inputs)["units"] if u["source_id"] == "answer-"+answer["action"]),
        source_id="answer-"+answer["action"], version=after.state["mandate"]["answers"],
        position=dict(start=span, end=span+len(vote)), value=vote)
    # The digest of all replies is not a citation of this particular reply.
    wrong = learn_coverage.check(**inputs, citations=[citation])
    assert wrong["rejected"] == [dict(index=0, reason="source_changed")]
    citation["version"] = next(s["version"] for s in inputs["sources"] if s["source_id"] == citation["source_id"])
    partial, = learn_coverage.check(**inputs, citations=[citation])["partial"]
    assert partial["position"] == citation["position"]
    assert held not in after.state["materials"]
    after.charge(1)


async def joined(flow, domain, *, ambiguous=False, goal=""):
    name, f, a, b = domain
    questions = [f"分子是否排除 {f}={a}", f"分母是否排除 {f}={a}" if ambiguous else f"分子是否排除 {f}={b}"]
    lines = [q+" 待定" for q in questions]
    path = "left."+f
    notes = [issue(path, lines[0], questions[0]+"？"),
             issue(("right."+f) if ambiguous else path, lines[1], questions[1]+"？")]
    text = goal + "。".join(lines)+"。"
    variants = []
    for first, second in ((True, True), (True, False), (False, True), (False, False)):
        always = dict(field=f, op="present", values=[])
        left = predicate(f, "ne", a) if first else always
        other = predicate(f, "ne", a if ambiguous else b) if second else always
        v = variant(f"剔除{int(first)}和{int(second)}", text,
                    left=left if ambiguous else {"all": [left, other]}, right=other if ambiguous else None)
        if goal:
            v["right"] = dict(op="count")
        variants.append(v)
    plan = draft(name, "，".join(questions)+"？", variants, issues=notes)
    original = await flow.begin(text, plan, {f: [a, b, "other", "remaining"]})
    original.charge(1)
    original.contrast("left.any[0].all[0]")
    original.contrast("right.any[0].all[0]" if ambiguous else "left.any[0].all[1]")
    return original


def proposed(flow, domain, indexes):
    _, field, *values = domain
    plan = flow.plan
    claims = [dict(kind="condition", slot="left."+field, quote=plan["issues"][i]["quote"],
                   start=flow.body.materials.index(plan["issues"][i]["quote"]), branch=1, op="ne", values=[values[i]])
              for i in indexes]
    variant_index = {(0, 1): 0, (0,): 1, (1,): 2}[indexes]
    return dict(single(plan, variant_index), grounding=dict(version=1, claims=claims),
                issues=[note for i, note in enumerate(plan["issues"]) if i not in indexes])


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,count", [
    ("分子排除 {f}={a}；分子排除 {f}={b}", 2),
    ("我选择 {f}!={a}；我选择 {f}!={b}", 2),
    ("分子排除 {f}={a}；我选择 {f}!={b}", 2),
    ("我选择 {f}!={b}；分子排除 {f}={a} 暂缓", 1),
    ("分子排除 {f}={a}；我反对 {f}!={b}", 1),
    ("我选择 {f}!={a}", 1),
])
async def test_compound_keeps_the_original_signed_assertions_and_only_live_spans(interview, domain, reply, count):
    before = await joined(interview, domain)
    _, f, a, b = domain
    text = reply.format(f=f, a=a, b=b)
    # Exercise both possible one-term proposals with the very same reply.
    # Neither the withheld term nor its neighbour can acquire authority.
    current = before
    for indexes in ([(0, 1)] if count == 2 else [(0,), (1,)]):
        candidate = proposed(interview, domain, indexes)
        after = await interview.answer(current, text, scope="left."+f, plan=candidate)
        assert len(after.state["notices"]) == 2-count
        assert len(after.state["grounding"]["claims"]) == count
        assert after.results[0]["inputs"]["left"]["support"] == 4-count
        for i, claim in zip(indexes, after.state["grounding"]["claims"], strict=True):
            assert claim["slot"] == "left."+f
            assert claim["values"] == [domain[2+i]]
            assert claim["quote"] == before.state["notices"][i]["quote"]
            assert after.state["materials"].startswith(claim["quote"], claim["start"])
            assert after.options[0]["execution"]["left"]["where"][0][i] == predicate(f, "ne", domain[2+i])
        if current is not before:
            assert after.results[0]["proof"]["membership"] != current.results[0]["proof"]["membership"]
        after.charge(1)
        current = after


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,ambiguous", [
    ("我选择 {f}!={a}", True), ("我选择 {f}={b}", False), ("我反对 {f}!={a}", False),
    ("我选择 {f}!=other", False), ("我选择分母 {f}!={a}", False),
    ("我选择 {f}!={a}；我反对 {f}!={a}", False), ("我选择第一项", False),
])
async def test_neither_an_ambiguous_attribute_nor_a_different_assertion_can_decide(interview, domain, reply, ambiguous):
    before = await joined(interview, domain, ambiguous=ambiguous)
    text = reply.format(f=domain[1], a=domain[2], b=domain[3])
    after = await interview.answer(before, text)
    assert len({d["id"] for d in after.decisions}) == 2
    assert after.state["notices"] == before.state["notices"]
    assert after.state["locations"] == before.state["locations"]
    assert after.state["proposal"] == before.state["proposal"]
    assert [d["position"] for d in after.decisions] == [
        "left.any[0].all[0]", "right.any[0].all[0]" if ambiguous else "left.any[0].all[1]"]
    # A second controlled contrast may be asked, never the same one twice.
    after.charge(2)


async def scoped(flow, domain):
    _, f, a, b = domain
    before = await joined(flow, domain, goal="计算占比。分子计数。分母计数。")
    plan = proposed(flow, domain, (0, 1))
    after = await flow.answer(before, f"我选择 {f}!={a}；我选择 {f}!={b}", scope="left."+f, plan=plan)
    after.offered_only(before, 0)
    after.charge(1)
    assert not after.state["notices"]
    assert {c["slot"] for c in after.state["grounding"]["claims"]} == {"left."+f}
    assert after.options[0]["execution"]["left"]["where"] == [[predicate(f, "ne", x) for x in (a, b)]]
    return after, plan


@pytest.mark.parametrize("domain", DOMAINS)
async def test_scoped_compound_representation_does_not_create_an_extra_unlocated_requirement(interview, domain):
    after, plan = await scoped(interview, domain)
    assert [g["position"] for g in after.state["inquiry"]["gaps"]] == ["registration"]
    assert after.results[0]["inputs"]["left"]["support"] == 2
    assert after.results[0]["inputs"]["right"]["support"] == 4
    wrong = deepcopy(plan)
    wrong["variants"][0]["left"]["where"]["all"].pop()
    restored = await interview.reload(after.view)
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(restored.state, wrong)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("mismatch", ["interview", "applies", "assertion", "basis", "issue", "support"])
async def test_no_borrowing_from_an_adjacent_vote_on_the_same_column(interview, domain, mismatch):
    after, _ = await scoped(interview, domain)
    inputs = learn_inventory._inputs(after.view["id"], after.state)
    unit, = [u for u in learn_coverage.inventory(**inputs)["units"] if u["source_id"] == "original"]
    items = [item for item in after.options[0]["items"] if item["label"].startswith("left.any[0].all[")]
    assert len(items) == 2 and items[0]["id"] != items[1]["id"]
    refs = [dict(item_id=item["id"], unit_id=unit["id"], source_id="original", version=unit["version"],
                 position=dict(start=c["start"], end=c["start"]+len(c["quote"])), value=c["quote"])
            for item, c in zip(items, after.state["grounding"]["claims"], strict=True)]
    good = learn_coverage.check(**inputs, citations=refs)
    assert [r["index"] for r in good["partial"]] == [0, 1] and not good["rejected"]
    # Mutate a detached copy. Neither the original event nor an adjacent
    # occurrence authorizes the substituted coordinate.
    chain = deepcopy(after.events)
    payload = chain[-1]["payload"]
    supplement = payload["answers"][0]
    first, second = payload["grounding"]["claims"]
    if mismatch == "interview":
        supplement["prior_head"] = chain[-1]["head"]
        refs[0]["version"] = chain[-1]["head"]
    elif mismatch == "applies":
        first["slot"] = "right."+domain[1]
        refs[0]["source_id"] = "T1"
    elif mismatch == "issue":
        supplement["issue_id"] = after.offer["issue_id"]
        refs[0]["unit_id"] = after.offer["issue_id"]
    elif mismatch == "assertion":
        first["values"] = second["values"]
        refs[0]["value"] = refs[1]["value"]
    elif mismatch == "basis":
        first["start"] = second["start"]
        refs[0]["position"] = refs[1]["position"]
    else:
        first["quote"] = second["quote"]
        refs[0]["source_id"] = "answer-"+supplement["action"]
    with pytest.raises(ValueError, match="event"):
        learning_events.project(chain)
    checked = learn_coverage.check(**inputs, citations=refs)
    assert [r["index"] for r in checked["rejected"]] == [0]
    assert checked["partial"] == good["partial"][1:]
    assert (await interview.reload(after.view)).events == after.events

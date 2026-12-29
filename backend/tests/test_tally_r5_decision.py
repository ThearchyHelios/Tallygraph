"""R5 interview scope, provenance and typed alternative ordering (F290–F299)."""
from copy import deepcopy

import pytest

from app.auth import current_mode
from app.auth.sessions import principal_of
from app.db.base import utcnow
from app.db.models import SourceSnapshot, User
from app.tally.contracts import Refusal
from app.tally.host import active_learning, agent, learning
from tests.m6_interviews import draft, interview, predicate, single, variant, wire  # noqa: F401


DOMAINS = [("机房温控", "heat", 27), ("图书流转", "days", 12)]


async def ask(flow, name="机房温控", field="heat", value=27):
    line = f"分母按 {field}>={value} 还是 {field}>{value} 待定"
    variants = [variant(meaning, line, right=predicate(field, op, value))
                for op, meaning in (("ge", "含起点"), ("gt", "严格超出"))]
    plan = draft(name, f"分母 {field} 的下界如何处理？", variants)
    original = await flow.begin("单位 %。" + line + "。", plan, {field: [value-1, value, value+1, value+2]})
    original.charge(1)
    assert original.view["progress"]["status"] == "interview"
    change, = original.contrast("right.any[0].all[0]")["comparisons"]
    assert change["inputs"]["right"]["removed"] == 1 and change["inputs"]["left"]["removed"] == 0
    assert [r["inputs"]["right"]["support"] for r in original.results] == [3, 2]
    return original


def unchanged(before, after):
    after.charge(1)
    assert after.state["inquiry"]["stop"] == "already_asked"
    assert after.contrast("right.any[0].all[0]")["question_id"] == before.decisions[0]["question_id"]
    assert [o["items"] for o in after.options] == [o["items"] for o in before.options]
    assert after.results == before.results


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply", [
    "我反对第二项，分母 {f}>{v}", "我不同意分母 {f}>{v}", "第二项，分母 {f}>{v}，我持反对意见",
    "第二项是指分母 {f}>{v}", "对方选择第二项，分母 {f}>{v}", "记录写着“我决定选第二项，分母 {f}>{v}”",
    "如获同意，我选择第二项，分母 {f}>{v}", "我选第二项，前提是分母 {f}>{v}",
    "我没有选择第二项，分母 {f}>{v}", "严格超出，我不赞成", "本轮暂缓，分母 {f}>{v}",
    "请解释第二项，分母 {f}>{v}", "我不反对分母 {f}>{v}", "两种方案都不接受，分母 {f}>{v}",
])
async def test_no_choice_from_a_referenced_proposition(interview, domain, reply):
    before = await ask(interview, *domain)
    after = await interview.answer(before, reply.format(f=domain[1], v=domain[2]))
    unchanged(before, after)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply", [
    "第二项", "我同意第二种方案。", "我选择第二项，因为需要一致的标准。",
    "我不选第一项，我明确选择第二项。", "经过讨论，我们决定采用第二个方案。",
    "正式采用分母 {f}>{v}。", "分母按 {f}>{v} 执行。", "选择第二项，也就是分母 {f}>{v}。",
    "严格超出", "我的决定是第二项。",
])
async def test_explicit_answers_apply_only_to_the_original_order(interview, domain, reply):
    before = await ask(interview, *domain)
    changed = deepcopy(interview.plan)
    changed["variants"].reverse()
    after = await interview.answer(before, reply.format(f=domain[1], v=domain[2]), plan=changed)
    after.charge(1)
    assert after.contrast("right.any[0].all[0]")["id"] == before.decisions[0]["id"]
    assert after.state["answers"][0]["issue_id"] == before.offer["issue_id"]
    assert [o["execution"] for o in after.options] == [o["execution"] for o in reversed(before.options)]
    assert after.options[1]["id"] != before.options[1]["id"]
    assert [r["inputs"]["right"]["support"] for r in after.results] == [2, 3]
    await interview.stale(after, before)


@pytest.mark.parametrize("reply", ["没有撤回原决定", "我否认撤回原决定", "别人说我撤回原决定", "“撤回原决定”只是引文",
                                    "即使撤回原决定，也得先说明原因", "我没有撤销上次的选择，仍按原决定执行。"])
async def test_only_an_actual_retraction_can_remove_an_existing_decision(interview, reply):
    before = await ask(interview)
    prior = await interview.answer(before, "第一项", plan=single(interview.plan, 0))
    prior.offered_only(before, 0)
    later = await interview.answer(prior, reply, kind="correction", plan=single(interview.plan, 0))
    later.offered_only(before, 0)
    assert later.state["answers"][0] == prior.state["answers"][0]
    later.charge(1)


@pytest.mark.parametrize("kind", ["decision", "correction"])
@pytest.mark.parametrize("reply", ["我改选第二项。", "我撤回上次的选择，改选第二项。"])
async def test_revision_replaces_only_the_selected_effect_and_keeps_its_origin(interview, kind, reply):
    before = await ask(interview)
    first = await interview.answer(before, "第一项", plan=single(interview.plan, 0))
    next_offer = await interview.answer(first, reply, kind=kind, plan=single(interview.plan, 1))
    first.offered_only(before, 0)
    next_offer.offered_only(before, 1)
    assert first.options[0]["execution"]["left"] == next_offer.options[0]["execution"]["left"]
    assert next_offer.results[0]["inputs"]["right"]["support"] == 2
    assert next_offer.state["answers"][1]["issue_id"] == first.offer["issue_id"]
    next_offer.charge(1)
    await interview.stale(next_offer, first)


async def test_source_change_must_not_enable_a_choice_hidden_from_the_respondent(interview):
    before = await ask(interview)
    body = interview.request(before, "第二项")
    async with interview.sessions() as session:
        other = User(username="another", kind="person", role="builder")
        session.add(other)
        await session.commit()
        principal = await principal_of(session, other, current_mode())
        snapshot = await session.get(SourceSnapshot, before.state["tables"]["T1"]["snapshot_id"])
        snapshot.retired_at = utcnow()
        await session.commit()
        for who, reason in [(principal, "study_missing"), (interview.actor, "snapshot_expired")]:
            with pytest.raises(Refusal) as failure:
                await learning.respond(session, who, before.view["id"], body)
            assert failure.value.code == reason
    assert len(interview.transport.requests) == 2


async def explanation(flow, domain, text, choice):
    _, field, value = domain
    before = await ask(flow, *domain)
    if choice is None:
        unchanged(before, await flow.answer(before, text))
        return
    proposed = single(flow.plan, choice)
    op = ("ge", "gt")[choice]
    claim = dict(kind="condition", slot="right." + field, op=op, values=[value],
                 quote=proposed["variants"][0]["quote"])
    proposed["grounding"] = dict(version=1, claims=[claim])
    alternative = dict(proposed, variants=single(flow.plan, 1-choice)["variants"])
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(before.state, alternative)
    later = await flow.answer(before, text, plan=proposed)
    later.offered_only(before, choice)
    later.charge(1)
    assert later.state["grounding"]["claims"][0]["op"] == op
    assert later.state["answers"][0]["revision"] == 2


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("template,choice", [
    ("我决定采用第二项，不含边界。", 1),
    ("我正式选择第一项，边界也计入。", 0),
    ("选择第二项，即分母 {f}>{v}。", 1),
    ("我赞成第一项，分母按 {f}>={v}。", 0),
    ("我反对第二项，不含边界。", None),
    ("不同意第一项，分母按 {f}>={v}。", None),
    ("我选择第一项，不含边界。", None),
    ("我选择第一项，分母按 {f}>{v}。", None),
])
async def test_explanation_must_agree_with_the_source_and_display_at_review(interview, domain, template, choice):
    await explanation(interview, domain, template.format(f=domain[1], v=domain[2]), choice)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("template,choice", [
    ("说明：分母 {f}>{v}。", None),
    ("复核第二项", None),
    ("举例说明，分母 {f}>{v}。", None),
    ("我选择第二项（分母 {f}>={v}）。", None),
    ("我选择第二项（分母 {f}>{v}）。", 1),
    ("我采用第一项：分母 {f}>={v}。", 0),
    ("我选择第二项，因为分母 {f}>{v}。", 1),
    ("我选择第二项，因为分母 {f}>={v}。", None),
    ("我选择第一项，理由是第二项。", None),
    ("我不选第二项，也就是分母 {f}>{v}。", None),
    ("我反对第一项。", None),
    ("我采用第二项，理由是边界不计入。", 1),
    ("我采用第二项，理由是边界计入。", None),
])
async def test_explanation_is_neither_an_independent_choice_nor_an_override(interview, domain, template, choice):
    await explanation(interview, domain, template.format(f=domain[1], v=domain[2]), choice)


@pytest.mark.parametrize("reply", ["撤回第二项", "撤回他人上次的决定", "撤回外部组先前的意见"])
async def test_retraction_object_must_match_the_previous_decision(interview, reply):
    before = await ask(interview)
    prior = await interview.answer(before, "第一项", plan=single(interview.plan, 0))
    later = await interview.answer(prior, reply, kind="correction", plan=single(interview.plan, 0))
    later.offered_only(before, 0)
    assert later.offer["receipt"]["kind"] == "propose"
    assert later.view["progress"]["effort"]["withdrawn"] == 0
    await interview.stale(later, before)


async def test_interview_and_original_choice_survive_an_unrelated_relogin_and_implicit_reselection(interview):
    before = await ask(interview)
    prior = await interview.answer(before, "第一项", plan=single(interview.plan, 0))
    restored = await interview.reload(prior.view)
    later = await interview.answer(restored, "我改选第二项。", kind="correction",
                                   issue_id="", plan=single(interview.plan, 1))
    prior.offered_only(before, 0)
    later.offered_only(before, 1)
    assert later.state["answers"][-1]["issue_id"] == ""
    assert later.events[0]["payload"]["mandate"] == before.state["mandate"]
    later.charge(1)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,choice", [("分子计数", 0), ("我同意分子按 {field} 求和", 1),
                                            ("分子不同意计数", None), ("分子反对按 {field} 求和", None)])
async def test_an_aggregation_mention_is_not_an_instruction(interview, domain, reply, choice):
    name, field, value = domain
    one = variant("按记录", "分子计数")
    two = variant("按总量", f"分子按 {field} 求和")
    two["left"] = dict(op="sum", field=field)
    plan = draft(name, "分子如何汇总？", [one, two])
    before = await interview.begin(f"分子计数还是分子按 {field} 求和", plan, {field: [value, value + 1]})
    assert [r["value"] for r in before.results] == ["2", str(2 * value + 1)]
    changed, = before.contrast("left.input")["comparisons"]
    assert changed["changes"]["eligibility"] == 0 and changed["changes"]["values"] == 2
    text = reply.format(field=field)
    after = await interview.answer(before, text, plan=plan if choice is None else single(plan, choice))
    if choice is None:
        assert after.state["proposal"] == before.state["proposal"]
    else:
        after.offered_only(before, choice)
        assert after.options[0]["execution"]["left"]["op"] == ("count", "sum")[choice]
    after.charge(1)

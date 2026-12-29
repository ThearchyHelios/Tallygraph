"""The prior and replacement proposals retain separate, verifiable histories."""
import pytest

from app.tally.host import active_learning, agent, learn_eligibility, learning, trials
from tests.m6_interviews import interview, single, wire  # noqa: F401
from tests.test_tally_r5_decision_dispute import POP
from tests.test_tally_r5_decision_revision import DOMAINS, expired, initial_proposal
from tests.test_tally_r5_decision_study import historical, open_study, study  # noqa: F401


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("reply,expected", [
    ("我撤回第一项。", "withdrawal"),
    ("我撤回总体 {f}={a}。", "withdrawal"),
    ("我撤回总体 {f}={a}，改选第二项。", "decision"),
    ("我撤回第一项，改选第二项，即总体 {f}={b}。", "decision"),
    ("我撤回总体 {f}={b}，改选第二项。", None),
    ("我撤回总体 {f}={a}，反对第二项。", None),
    ("我撤回总体 {f}={a}，改选第二项，即总体 {f}={a}。", None),
    ("我撤回分母 {f}={a}。", None),
    ("我没有撤回总体 {f}={a}。", None),
    ("我改选总体 {f}=unknown。", None),
])
async def test_withdrawn_object_and_replacement_are_both_checked_before_commit(interview, domain, reply, expected):
    original, prior = await initial_proposal(interview, domain)
    _, field, a, b = domain
    text = reply.format(f=field, a=a, b=b)
    path = "population."+field
    plan = interview.plan
    if expected == "decision":
        claim = dict(kind="condition", slot=path, op="eq", values=[b], quote=plan["variants"][1]["quote"])
        replacement = dict(single(plan, 1), grounding=dict(version=1, claims=[claim]))
        wrong = dict(replacement, variants=single(plan, 0)["variants"])
        with pytest.raises(agent.Repair, match="引文声明"):
            active_learning.candidate(prior.state, wrong)
    elif expected == "withdrawal":
        replacement = plan
    else:
        replacement = single(plan, 0)
    after = await interview.answer(prior, text, kind="correction", scope=path, issue_id="", plan=replacement)
    assert after.state["answers"][0]["prior_head"] == original.event["head"]
    assert after.state["answers"][1]["prior_head"] == prior.event["head"]
    assert after.view["progress"]["effort"]["withdrawn"] == 0
    if expected == "withdrawal":
        assert after.contrast(POP)["question_id"] == original.decisions[0]["question_id"]
        assert after.state["locations"] == original.state["locations"]
        assert after.state["inquiry"]["stop"] == "already_asked"
    elif expected == "decision":
        after.offered_only(original, 1)
        assert after.state["grounding"]["claims"][0]["values"] == [b]
        assert prior.state["locations"] != after.state["locations"]
    else:
        after.offered_only(original, 0)
        assert prior.state["locations"] == after.state["locations"]
    after.charge(1)
    await interview.stale(after, prior)


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("mode", ["changed", "wrong", "denied", "other", "old"])
async def test_scope_source_and_current_choice_must_all_match(interview, domain, mode):
    original, prior = await initial_proposal(interview, domain)
    text = {"wrong": "我撤回第二项", "denied": "我反对撤回第一项",
            "other": "我撤回第一项，改选第二项"}.get(mode, "我撤回第一项")
    scope = "right" if mode == "other" else "population"
    if mode == "changed":
        await expired(interview, prior, text, scope)
        return
    if mode == "old":
        previous = prior
        prior = await interview.answer(prior, "我改选第二项", kind="correction", plan=single(interview.plan, 1))
        await interview.stale(prior, previous, text, kind="correction", scope=scope)
    index = int(mode == "old")
    after = await interview.answer(prior, text, kind="correction", scope=scope, plan=single(interview.plan, index))
    after.offered_only(original, index)
    assert after.state["answers"][-1]["issue_id"] == prior.offer["issue_id"]
    assert after.view["progress"]["effort"]["withdrawn"] == 0
    assert after.state["locations"] == prior.state["locations"]
    after.charge(1)


@pytest.mark.parametrize("study", [("fiber", "weave", "linen", "twill"), ("ridge", "gauge", "north", "ice")],
                         indirect=True)
@pytest.mark.parametrize("mode", ["qualified", "withdraw_and_choose", "withdraw"])
async def test_reloaded_interview_replaces_only_an_authorized_choice_and_keeps_the_preview(study, mode):
    flow, (field, _, a, _) = study
    initial = await open_study(study, "population")
    path = "population."+field
    first = await flow.answer(initial, "我选择第一项。", scope=path, plan=single(flow.plan, 0))
    first.offered_only(initial, 0)
    previous = await flow.reload(first.view)
    text = {"qualified": f"我改选第二项，即总体 {field}=other。",
            "withdraw_and_choose": f"我撤回总体 {field}={a}，改选第二项。",
            "withdraw": f"我撤回总体 {field}={a}。"}[mode]
    proposal = flow.plan if mode == "withdraw" else single(flow.plan, 1)
    next_offer = await flow.answer(previous, text, kind="correction", scope=path, issue_id="", plan=proposal)
    next_offer.charge(1)
    assert next_offer.state["answers"][1]["prior_head"] == previous.event["head"]
    if mode == "withdraw":
        assert next_offer.state["proposal"] == initial.state["proposal"]
        assert next_offer.contrast(POP)["question_id"] == initial.decisions[0]["question_id"]
        assert next_offer.state["inquiry"]["stop"] == "already_asked"
    else:
        next_offer.offered_only(initial, 1)
        assert next_offer.results[0]["proof"]["membership"] != first.results[0]["proof"]["membership"]
    await historical(flow, initial)
    await flow.stale(next_offer, previous)
    # Manual observation reopens the two synthetic projections. A fresh,
    # complete result still has no signed basis for a review preview.
    async with flow.sessions() as session:
        view = await trials.trial(session, flow.actor, initial.view["id"],
                                  trials.Trial(revision=next_offer.view["revision"]))
        assert view["progress"]["can_submit"] is False
        assert view["resources"]["used"]["trials"] == next_offer.view["resources"]["used"]["trials"] + 1
        assert view["trial"]["feedback"]["results"] == next_offer.results
        assert {r["execution_id"] for r in view["trial"]["receipts"]} == {view["resources"]["action"]}
        saved = await learning.study(session, flow.actor, view["id"], view["revision"])
        assert learn_eligibility.current(saved) is False
        assert saved.state["learning_events"][:-1] == next_offer.events
        assert saved.state["learning_events"][-1]["kind"] == "trial"
        assert saved.state["answers"] == next_offer.state["answers"]

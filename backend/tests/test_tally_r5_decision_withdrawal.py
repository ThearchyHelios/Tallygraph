"""A replacement must prove the previous object and the new one separately."""
import pytest

from app.db.base import SessionLocal
from app.tally.host import learning, trials
from app.tally.host.learn_knowledge import offered_choices
from tests.test_tally_r5_decision import resume, store
from tests.test_tally_r5_decision_dispute import offered
from tests.test_tally_r5_decision_revision import DOMAINS, decided
from tests.test_tally_r5_decision_study import alternatives
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401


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
def test_withdrawn_object_and_replacement_are_both_checked_before_commit(domain, reply, expected):
    state, key, prop = decided(domain)
    text = reply.format(f=domain[1], a=domain[2], b=domain[3])
    data, mem, review = resume(state, text, kind="correction", scope="population."+domain[1], discover=True)
    prior, latest = mem.answers
    if expected is None:
        assert prior["state"] == "decision" and not latest["applies"]
        assert mem.ledger["excluded"][0]["current"]
        return
    assert latest["state"] == expected and latest["interview"] == prior["interview"], latest
    assert latest["issue_id"] == key and prior["until"] == latest["revision"]
    assert not mem.ledger["excluded"][0]["current"]
    if expected == "decision":
        assert latest["choice"] == 1 and latest["replaces"] == prior["revision"]
        assert mem.book.read(latest["basis"]).startswith("改选第二项")
        assert not mem.pending() and not review.conflicts
    else:
        assert prior["state"] == "withdrawn" and latest["withdraws"] == prior["revision"]
        assert [r["id"] for r in mem.pending()] == [key]
        again = offered(mem, prop)
        assert again["id"] == key
        mem.asked(again, prop["question"])
        saved = store(data, mem, review, prop)
        assert offered_choices(saved, key)["revision"] == latest["revision"]


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("mode", ["changed", "wrong", "denied", "other", "old"])
def test_scope_source_and_current_choice_must_all_match(domain, mode):
    state, key, _ = decided(domain)
    if mode == "changed":
        state["tables"]["items"]["snapshot_id"] = "other"
    text = {"wrong": "我撤回第二项", "denied": "我反对撤回第一项",
            "other": "我撤回第一项，改选第二项"}.get(mode, "我撤回第一项")
    if mode == "old":
        state = store(*resume(state, "我改选第二项", kind="correction", discover=True))
    expected = state["knowledge"]["issues"][0]["answer"]
    scope = "right" if mode == "other" else "population"
    _, mem, _ = resume(state, text, issue=key, kind="correction", scope=scope, discover=True)
    assert not mem.new["applies"] and mem.issues[0].get("answer") == expected
    assert mem.answer_for(mem.issues[0])["state"] == "decision"


@pytest.mark.parametrize("study", [("fiber", "weave", "linen", "twill"), ("ridge", "gauge", "north", "ice")],
                         indirect=True)
@pytest.mark.parametrize("mode", ["qualified", "withdraw_and_choose", "withdraw"])
async def test_reloaded_interview_replaces_only_an_authorized_choice_and_keeps_the_preview(study, mode):
    t = study
    body, plan = alternatives(t, "population")
    scripted(t, plan, plan)
    initial = await learning.begin(t.s, t.p, body)
    progress = initial["progress"]
    offer = progress["offer"]
    assert progress["status"] == "interview" and initial["resources"]["used"]["interviews"] == 1
    path = "population."+t.names[0]
    first, second = (dict(plan, question="", variants=[v]) for v in plan["variants"])
    async with SessionLocal() as session:
        reply = learning.Continue(revision=initial["revision"], consent=body.consent, issue_id=progress["issue_id"],
                                  response="我选择第一项。", scope=path, answer_kind="decision")
        t.wire.responses.clear()
        scripted(t, first, first)
        accepted = await learning.respond(session, t.p, initial["id"], reply)
        assert accepted["progress"]["can_submit"] and not accepted["progress"]["issue_id"]
        assert accepted["proposal"]["variants"] == [offer["variants"][0]]
    async with SessionLocal() as session:
        previous = await learning.study(session, t.p, initial["id"], accepted["revision"])
        old = previous.state["knowledge"]["answers"][0]
        text = {"qualified": f"我改选第二项，即总体 {t.names[0]}=other。",
                "withdraw_and_choose": f"我撤回总体 {t.operands[0]}，改选第二项。",
                "withdraw": f"我撤回总体 {t.operands[0]}。"}[mode]
        change = learning.Continue(revision=previous.revision, consent=body.consent, response=text,
                                   scope=path, answer_kind="correction")
        t.wire.responses.clear()
        scripted(t, *([plan if mode == "withdraw" else second] * 3))
        revised = await learning.respond(session, t.p, previous.id, change)
    async with SessionLocal() as session:
        saved = await learning.study(session, t.p, initial["id"], revised["revision"])
        view = learning.view(saved)
        prior, last = view["knowledge"]["answers"]
        assert last["applies"] == [path] and last["interview"] == old["interview"], last
        assert last["issue_id"] == progress["issue_id"] and prior["until"] == last["revision"]
        current = view["progress"]
        if mode == "withdraw":
            assert last["state"] == "withdrawal" and current["status"] == "interview"
            assert not current["can_submit"] and current["conflicts"]
            assert current["offer"]["revision"] == saved.revision
            assert current["offer"]["variants"] == offer["variants"]
            assert view["resources"]["used"]["interviews"] == 2
        else:
            assert last["state"] == "decision" and last["choice"] == 1
            assert prior["state"] == "superseded" and last["replaces"] == prior["revision"]
            assert current["can_submit"], (current, view["knowledge"]["gaps"])
            assert view["proposal"]["variants"] == [offer["variants"][1]]
            assert view["resources"]["used"]["interviews"] == 1
            preview = trials.Decision(revision=saved.revision, index=0, basis="独立复取改选", independent=True)
            assert (await trials.decide(session, t.p, saved.id, preview, preview=True))["risk"] == "new"

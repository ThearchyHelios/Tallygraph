"""A metered question and a supplement never speak for an authorized signer."""
from copy import deepcopy

import pytest

from app.db.base import SessionLocal
from app.tally.contracts import Refusal
from app.tally.host import active_learning, agent, learn_eligibility, learn_reextract, learn_signing, learning, trials
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401


def alternatives(t):
    name = t.names[0]
    codes = [t.rows[i][2] for i in (0, 3)]
    options = [f"{name}={v}" for v in codes]
    quote = "只纳入 " + " 的记录还是只纳入 ".join(options) + " 的记录待定。"
    text = ("统计记录数。records 为实际明细表。register 是独立应报清单。"
            "业务日 stamp。唯一键 serial。两表按相同业务日和完整标识逐项对应。" + quote)
    body = t.body.model_copy(update={"materials": text})
    plan = deepcopy(t.plan)
    plan["question"] = f"记录纳入条件应采用 {options[0]} 还是 {options[1]}？"
    plan["variants"] = [dict(quote=quote, meaning="只纳入 "+options[i]+" 的记录", left=dict(op="count"),
                             population=dict(field=name, op="eq", values=[code])) for i, code in enumerate(codes)]
    plan["grounding"] = dict(version=1, claims=[
        dict(kind="condition", variant=i+1, slot="population."+name, table="T1",
             quote=options[i], op="eq", values=[value])
        for i, value in enumerate(codes)])
    return body, plan


async def test_choice_of_records_is_retrievable_and_only_changes_population(study):
    t = study
    body, plan = alternatives(t)
    scripted(t, plan, plan)
    before = await learning.begin(t.s, t.p, body)
    progress = before["progress"]
    assert not progress["can_submit"]
    assert progress["status"] == "interview" and before["resources"]["used"]["interviews"] == 1
    offer = progress["registration"]
    assert offer["confirmed_option"] is None
    assert before["question"] and len(offer["options"]) == 2
    assert all(v["population"] and not v["left"]["where"] for v in before["proposal"]["variants"])
    feedback = before["trial"]["feedback"]
    assert [r["value"] for r in feedback["results"]] == ["2", "2"]
    assert feedback["comparisons"][0]["population_changed"] == 4

    async with SessionLocal() as session:
        saved = await learning.study(session, t.p, before["id"], before["revision"])
        assert learning.view(saved)["progress"]["registration"] == offer
        reply = learning.Continue(revision=saved.revision, consent=body.consent, answer_kind="decision",
                                  issue_id=progress["issue_id"], response="我选择第二项。")
        chosen = dict(plan, variants=[plan["variants"][1]], question="")
        chosen["grounding"] = dict(version=1, claims=[dict(plan["grounding"]["claims"][1], variant=1)])
        assert not t.wire.responses
        scripted(t, chosen, plan)
        after = await learning.respond(session, t.p, saved.id, reply)
        assert not after["progress"]["can_submit"]
        assert after["resources"]["used"]["interviews"] == 1
        assert after["proposal"]["variants"] == [before["proposal"]["variants"][1]]
        assert after["materials"] == before["materials"]
        assert after["answers"][-1]["kind"] == "supplement"
        assert after["answers"][-1]["issue_id"] == offer["issue_id"]
        update = after["progress"]["registration"]
        assert update["confirmed_option"] is None
        assert update["options"][0]["execution"] == offer["options"][1]["execution"]
        assert update["options"][0]["id"] != offer["options"][1]["id"]
        latest = await learning.study(session, t.p, before["id"], after["revision"])
        state = learn_signing.projection(latest)["current"]
        await learn_signing._independent_receipt(session, latest, state)
        claim, = state["grounding"]["claims"]
        assert claim["slot"] == "population." + t.names[0]
        review = learn_reextract.review(state)
        assert review["status"] == "compared"
        assert any(d["path"] == "second.variants[0]" for d in review["pending"])
        assert not learn_eligibility.current(latest)
        decision = trials.Decision(revision=latest.revision, index=0, basis="未确认", independent=False)
        with pytest.raises(Refusal) as error:
            await trials.decide(session, t.p, latest.id, decision, preview=True)
        assert error.value.code == "pending_knowledge"


async def test_transferring_the_choices_to_a_component_stops_before_a_display(study):
    t = study
    body, plan = alternatives(t)
    for v in plan["variants"]:
        v["left"]["where"] = v.pop("population")
    inputs = dict(materials=body.materials, tables=await learning.tables(t.s, body.sources, t.p))
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(inputs, plan)
    scripted(t, *([plan] * 6))
    invalid = await learning.begin(t.s, t.p, body)
    assert not invalid["progress"]["can_submit"] and not invalid["progress"].get("offer")
    assert not invalid.get("trial")
    assert not invalid["progress"].get("registration") and not invalid.get("proposal")
    assert invalid["progress"]["status"] == "error" and not invalid["interview_open"]
    decision = trials.Decision(revision=invalid["revision"], index=0, basis="检查错误位置", independent=False)
    with pytest.raises(Refusal):
        await trials.decide(t.s, t.p, invalid["id"], decision, preview=True)

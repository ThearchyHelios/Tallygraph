"""Preserve the source role through a saved, billed choice on the real Host."""
from copy import deepcopy

import pytest

from app.db.base import SessionLocal
from app.tally.contracts import Refusal
from app.tally.host import learning, trials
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
    return body, plan


async def test_choice_of_records_is_retrievable_and_only_changes_population(study):
    t = study
    body, plan = alternatives(t)
    scripted(t, plan, plan)
    before = await learning.begin(t.s, t.p, body)
    progress = before["progress"]
    assert progress["status"] == "interview", (progress, before["knowledge"]["gaps"])
    assert not progress["can_submit"] and before["resources"]["used"]["interviews"] == 1
    offer = progress["offer"]
    assert offer["question"] == plan["question"] and offer["variants"] == before["proposal"]["variants"]
    assert all(v["population"] and not v["left"]["where"] for v in offer["variants"])
    feedback = before["trial"]["feedback"]
    assert [r["value"] for r in feedback["results"]] == ["2", "2"]
    assert feedback["comparisons"][0]["population_changed"] == 4

    async with SessionLocal() as session:
        saved = await learning.study(session, t.p, before["id"], before["revision"])
        assert learning.view(saved)["progress"]["offer"] == offer
        reply = learning.Continue(revision=saved.revision, consent=body.consent, answer_kind="decision",
                                  issue_id=progress["issue_id"], response="我选择第二项。")
        chosen = dict(plan, variants=[plan["variants"][1]], question="")
        t.wire.responses.clear()
        scripted(t, chosen, chosen)
        after = await learning.respond(session, t.p, saved.id, reply)
        assert after["progress"]["can_submit"], (after["progress"], after["knowledge"]["gaps"])
        assert after["resources"]["used"]["interviews"] == 1
        assert after["proposal"]["variants"] == [offer["variants"][1]]
        assert sum(e["kind"] == "asked" for e in after["knowledge"]["events"]) == 1
        assert after["knowledge"]["answers"][-1]["choice"] == 1
        claim, = after["knowledge"]["claims"]
        assert {c["slot"] for c in claim["conditions"]} == {"population." + t.names[0]}
        latest = await learning.study(session, t.p, before["id"], after["revision"])
        assert latest.state["proposal"] == after["proposal"]
        decision = trials.Decision(revision=latest.revision, index=0, basis="独立登记已逐项核对", independent=True)
        assert (await trials.decide(session, t.p, latest.id, decision, preview=True))["risk"] == "new"


async def test_transferring_the_choices_to_a_component_stops_before_a_display(study):
    t = study
    body, plan = alternatives(t)
    for v in plan["variants"]:
        v["left"]["where"] = v.pop("population")
    scripted(t, *([plan] * 6))
    invalid = await learning.begin(t.s, t.p, body)
    assert not invalid["progress"]["can_submit"] and not invalid["progress"].get("offer")
    assert not invalid.get("trial")
    assert any(g["slot"] == "population."+t.names[0] for g in invalid["knowledge"]["gaps"])
    decision = trials.Decision(revision=invalid["revision"], index=0, basis="检查错误位置", independent=True)
    with pytest.raises(Refusal):
        await trials.decide(t.s, t.p, invalid["id"], decision, preview=True)

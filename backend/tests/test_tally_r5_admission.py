"""A presented policy choice has to resolve the originating conflict and only that conflict."""
from tests.test_tally_r5_logic_scope_study import alternatives
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401
from app.db.base import SessionLocal
from app.tally.host import learning
from tests.test_tally_r5_flow import submit_and_reopen
import pytest


@pytest.mark.parametrize("choice", [0, 1, None])
async def test_two_sources_in_conflict_offer_an_actual_choice(study, choice):
    t = study
    body, plan = alternatives(t)
    intro = body.materials.split(plan["variants"][0]["quote"])[0]
    parts = [f"总体只纳入 {t.names[0]}={t.rows[i][2]} 的记录。" for i in (0, 3)]
    body = body.model_copy(update={"materials": intro + "".join(parts)})
    for v, text in zip(plan["variants"], parts):
        v["quote"] = text
    scripted(t, *([plan]*6))
    before = await learning.begin(t.s, t.p, body)
    p = before["progress"]
    assert before.get("trial"), (p["reason"], before["knowledge"]["gaps"])
    assert p["status"] == "interview" and p.get("offer"), (p["reason"], [
        (i["slot"], i["state"], i["question"], i["refs"], i.get("paths"))
        for i in before["knowledge"]["issues"]])
    assert not p["can_submit"] and before["resources"]["used"]["interviews"] == 1
    assert p["offer"]["variants"] == before["proposal"]["variants"]
    assert before["trial"]["feedback"]["comparisons"][0]["population_changed"] == 4
    async with SessionLocal() as session:
        saved = await learning.study(session, t.p, before["id"], before["revision"])
        assert learning.view(saved)["progress"]["offer"] == p["offer"]
        reply = learning.Continue(revision=saved.revision, consent=body.consent, answer_kind="decision",
                                  issue_id=p["issue_id"],
                                  response=["选择第一项。", "选择第二项。"][choice] if choice is not None else "我反对第二项。")
        chosen = dict(plan, variants=[plan["variants"][choice or 0]], question="")
        t.wire.responses.clear()
        scripted(t, *([chosen]*6))
        after = await learning.respond(session, t.p, saved.id, reply)
        assert after["resources"]["used"]["interviews"] == 1
        if choice is None:
            assert not after["progress"]["can_submit"]
            assert after["knowledge"]["answers"][-1]["state"] != "decision"
        else:
            assert after["progress"]["can_submit"], (after["progress"]["reason"], after["knowledge"]["gaps"])
            assert after["proposal"]["variants"] == [p["offer"]["variants"][choice]]
            await submit_and_reopen(t.p, after)

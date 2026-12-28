"""Controls for subjects and changes to the predicate itself, via the learning service."""
import pytest

from app.db.base import SessionLocal, new_id
from app.tally.host import learning
from app.tally.host.learn_sources import Sources
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401
from tests.test_tally_r8_scope import check_members, examine, scenario


def original(book, clause):
    start = book.text.rindex(clause)
    return book.disposition(start, start + len(clause))


@pytest.mark.parametrize("event,plan,live,permitted", [
    ("refusal", "omit", False, True),
    ("refusal", "keep", False, False),
    ("report", "keep", True, True),
    ("other-op", "keep", True, True),
    ("other-value", "keep", True, True),
    ("other-role", "keep", True, True),
    ("history", "keep", True, True),
    ("limited", "keep", True, False),
    ("change", "keep", True, True),
    ("change", "omit", True, False),
    ("change-withdraw", "omit", False, True),
    ("change-withdraw", "keep", False, False),
])
async def test_effect_is_local_to_the_named_predicate(study, event, plan, live, permitted):
    body, proposal, acts, ratio = scenario(study, "PWS", plan)
    target = acts["S"]
    atom = acts["X"].removeprefix("撤销")
    role = "分母" if ratio else "总体"
    if event.startswith("change"):
        prior = f"{role}只计 {study.names[0]}=other"
        change = f"{role}改为 {study.operands[0]}"
        tail = [prior, change]
        if event == "change-withdraw":
            tail.extend([acts["W"], acts["S"], acts["X"]])
        else:
            target = change
        text = body.materials[:body.materials.rindex(acts["P"])] + "。".join(tail) + "。"
    else:
        addition = {
            "refusal": "反对" + atom,
            "report": "转述" + acts["X"],
            "other-op": acts["X"].replace("=", "≠"),
            "other-value": acts["X"].split("=")[0] + "=other",
            "other-role": acts["U"],
            "history": "旧版2032年" + acts["X"],
            "limited": "2034年" + acts["P"],
        }[event]
        text = body.materials + addition + "。"
    item = await examine(study, body.model_copy(update={"materials": text}), proposal)
    book = Sources(item)
    assert original(book, target)["active"] is live
    if event.startswith("change"):
        assert not original(book, prior)["active"]
    assert item["progress"]["can_submit"] is permitted, item["progress"]["reason"]
    if permitted:
        check_members(item["trial"]["feedback"]["results"][0], ratio, live)
    else:
        assert not item.get("trial")


@pytest.mark.parametrize("owner", ["T1", "records"])
@pytest.mark.parametrize("plan", ["keep", "omit"])
async def test_qualified_withdrawal(study, owner, plan):
    body, proposal, acts, ratio = scenario(study, "PWS", plan)
    action = acts["X"].replace(" ", f" {owner} ", 1)
    body = body.model_copy(update={"materials": body.materials + action + "。"})
    item = await examine(study, body, proposal)
    book = Sources(item)
    prior = original(book, acts["S"])
    notice = original(book, action)
    trial = item.get("trial")
    if trial:
        check_members(trial["feedback"]["results"][0], ratio, plan == "keep")
    assert item["progress"]["can_submit"] is (plan == "omit"), (
        prior["active"], notice["active"], item["progress"]["reason"], item["knowledge"]["gaps"])
    assert not notice["active"] and prior["currency"] == "retired"
    assert prior["basis"] == [prior["ref"], notice["ref"]]
    assert bool(trial) is (plan == "omit")


@pytest.mark.parametrize("plan", ["keep", "omit"])
async def test_corrected_original_and_read_only_prior(study, plan):
    t = study
    body, proposal, acts, ratio = scenario(t, "PWS", "keep")
    before = await examine(t, body, proposal)
    assert before["progress"]["can_submit"]
    request = learning.Continue(request_id=new_id(), revision=before["revision"], consent=body.consent,
                                answer_kind="correction", response=acts["X"] + "。",
                                scope=("right." if ratio else "population.") + t.names[0])
    t.wire.responses.clear()
    scripted(t, *([scenario(t, "PWS", plan)[1]] * 6))
    async with SessionLocal() as session:
        after = await learning.respond(session, t.p, before["id"], request)
        calls = len(t.wire.requests)
        same = await learning.respond(session, t.p, before["id"], request)
        old = await learning.begin(session, t.p, body)
    assert same == after and len(t.wire.requests) == calls
    assert old["historical"] and not old["progress"]["can_submit"]
    assert old["resources"] == before["resources"] and old["trial"] == before["trial"]
    assert after["revision"] > before["revision"]
    source = original(Sources(after), acts["S"])
    assert not source["active"], (source, after["progress"]["can_submit"], after["progress"]["reason"])
    if after["progress"]["can_submit"]:
        assert plan == "omit"
        check_members(after["trial"]["feedback"]["results"][0], ratio, False)
    else:
        assert after["progress"]["reason"] and not after["progress"]["verification"]["submit"]

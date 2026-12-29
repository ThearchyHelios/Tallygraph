"""Controls for subjects and changes to the predicate itself, via the learning service."""
import pytest

from app.db.base import SessionLocal, new_id
from app.tally.contracts import Refusal
from app.tally.host import learn_eligibility, learn_reextract, learn_signing, learning
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401
from tests.test_tally_r8_scope import check_members, examine, scenario, second_reading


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
    issue = addition if event == "limited" else None
    item = await examine(study, body.model_copy(update={"materials": text}), proposal, plan,
                         scoped=live, unresolved=issue)
    assert target in item["materials"]
    if event.startswith("change"):
        assert item["materials"].rindex(prior) < item["materials"].rindex(change)
    # The legacy acceptance flag describes agreement, not the authority to sign.
    assert permitted is ((plan == "keep") == live and issue is None)


@pytest.mark.parametrize("owner", ["T1", "records"])
@pytest.mark.parametrize("plan", ["keep", "omit"])
async def test_qualified_withdrawal(study, owner, plan):
    body, proposal, acts, ratio = scenario(study, "PWS", plan)
    action = acts["X"].replace(" ", f" {owner} ", 1)
    body = body.model_copy(update={"materials": body.materials + action + "。"})
    item = await examine(study, body, proposal, plan, scoped=False)
    assert item["materials"].rindex(acts["S"]) < item["materials"].rindex(action)
    assert item["proposal"]["fact"]["table"] == "T1"
    assert item["tables"]["T1"]["table"] == "records"


@pytest.mark.parametrize("plan", ["keep", "omit"])
async def test_corrected_original_and_read_only_prior(study, plan):
    t = study
    body, proposal, acts, ratio = scenario(t, "PWS", "keep")
    before = await examine(t, body, proposal, "keep", scoped=True)
    request = learning.Continue(request_id=new_id(), revision=before["revision"], consent=body.consent,
                                issue_id=before["progress"]["issue_id"], answer_kind="correction", response=acts["X"] + "。",
                                scope=("right." if ratio else "population.") + t.names[0])
    scripted(t, scenario(t, "PWS", plan)[1], second_reading(t, scoped=True))
    async with SessionLocal() as session:
        after = await learning.respond(session, t.p, before["id"], request)
        assert not after["progress"]["can_submit"]
        calls = len(t.wire.requests)
        same = await learning.respond(session, t.p, before["id"], request)
        old = await learning.begin(session, t.p, body)
    assert same == after and len(t.wire.requests) == calls
    assert old["historical"] and not old["progress"]["can_submit"]
    assert old["resources"] == before["resources"] and old["trial"] == before["trial"]
    assert after["revision"] > before["revision"]
    assert not after["progress"]["verification"]["submit"]
    assert after["materials"] == old["materials"] == body.materials
    assert after["answers"][-1]["response"] == request.response
    assert after["answers"][-1]["scope"] == request.scope
    assert after["inventory"]["version"] != before["inventory"]["version"]
    assert after["progress"]["issue_id"] != before["progress"]["issue_id"]
    check_members(after["trial"]["feedback"]["results"][0], ratio, plan)
    async with SessionLocal() as session:
        row = await learning.study(session, t.p, before["id"], after["revision"])
        assert not learn_eligibility.current(row) and not row.live_signature
        state = learn_signing.projection(row)["current"]
        await learn_signing._independent_receipt(session, row, state)
        review = learn_reextract.review(state)
        assert review["status"] == "compared"
        paths = {d["path"] for d in review["pending"]}
        delta = "variants[0].right" if ratio else "variants[0].population"
        assert (delta in paths) is (plan == "omit")
        with pytest.raises(Refusal) as stale:
            await learning.study(session, t.p, row.id, before["revision"])
        assert stale.value.code == "stale_study"

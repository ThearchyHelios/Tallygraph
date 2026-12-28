"""One retraction may cite the original selection in more than one way."""
import pytest

from app.db.base import SessionLocal, new_id
from app.tally.contracts import Refusal
from app.tally.host import learning, trials
from app.tally.host.learn_knowledge import decision_gaps, unusable
from tests.test_tally_r5_decision_study import alternatives
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401


DOMAINS = [("basin", "gate", "lake", "sluice"), ("binding", "finish", "thread", "matte")]


def compare(t):
    if t.names[0] == "basin":
        body, plan = alternatives(t, "population")
        return body, plan, "population.basin", "总体", "lake", ({"0", "1"}, {"2", "3"})
    quote = "条件采用 finish=matte 还是 finish=other 待定。"
    text = ("统计记录数。records 为实际明细表。register 是独立应报清单。"
            "业务日 stamp。唯一键 serial。两表按相同业务日和完整标识逐项对应。" + quote)
    variants = [dict(quote=quote, meaning=f"finish={code} 的记录",
                     left=dict(op="count", where=dict(field="finish", op="eq", values=[code])))
                for code in ("matte", "other")]
    plan = dict(t.plan, variants=variants, question="条件按 finish 的哪种解释执行？")
    body = t.body.model_copy(update={"materials": text})
    return body, plan, "left.finish", "第一输入", "matte", ({"0", "2"}, {"1", "3"})


async def advance(t, uid, body, plan):
    t.wire.responses.clear()
    scripted(t, *([plan] * 6))
    request = body.model_copy(update={"request_id": new_id()})

    async def call():
        async with SessionLocal() as s:
            if uid:
                return await learning.respond(s, t.p, uid, request)
            return await learning.begin(s, t.p, request)

    state = await call()
    calls = len(t.wire.requests)
    assert await call() == state
    async with SessionLocal() as s:
        assert learning.view(await learning.study(s, t.p, state["id"], state["revision"])) == state
    assert len(t.wire.requests) == calls
    return state, request


async def preview(t, state, allowed):
    body = trials.Decision(revision=state["revision"], index=0, independent=True, basis="合成快照逐键比对")
    async with SessionLocal() as s:
        if allowed:
            assert (await trials.decide(s, t.p, state["id"], body, preview=True))["risk"] == "new"
        else:
            with pytest.raises(Refusal) as failure:
                await trials.decide(s, t.p, state["id"], body, preview=True)
            return failure.value.code


def selected(plan, index):
    return dict(plan, question="", variants=[plan["variants"][index]])


@pytest.mark.parametrize("study", DOMAINS, indirect=True, ids=["population", "input"])
@pytest.mark.parametrize("text,draft,outcome", [
    ("我撤回第一项，即 {a}，改选第二项。", 1, "switch"),
    ("我撤回第一项，改选第二项。", 1, "switch"),
    ("我撤回第一项，即 {b}，改选第二项。", 1, "uncertain"),
    ("我撤回第一项，即 {a}。", None, "withdraw"),
    ("我撤回第一项，即 {b}。", None, "uncertain"),
    ("我撤回第一项，即 {a}，改选第二项。", 0, "switch"),
    ("我撤回第一项，即 分母 {field}={code}，改选第二项。", 1, "uncertain"),
    ("我撤回第一项（{a}），改选第二项。", 1, "switch"),
    ("我撤回第一项（{b}），改选第二项。", 1, "uncertain"),
    ("我撤回第一项，即 {a}，也就是 {a}，改选第二项。", 1, "switch"),
    ("我撤回第一项，即 {a}，也就是 {b}，改选第二项。", 1, "uncertain"),
    ("我撤回之前的决定，即 {a}，改选第二项。", 1, "switch"),
    ("我撤回之前的决定，即 {b}，改选第二项。", 1, "uncertain"),
    ("我撤回第一项，即 {other}，改选第二项。", 1, "uncertain"),
    ("我撤回第一项，即 {a}，改选第二项，即 {a}。", None, "withdraw"),
    ("我撤回第一项（改选第二项），改选第二项。", 1, "uncertain"),
    ("我撤回第一项（；），改选第二项。", 1, "uncertain"),
], ids=["T", "E", "X", "W", "Y", "F", "N", "I+", "I-", "M+", "M-", "R+", "R-", "Z", "H", "J", "K"])
async def test_reference_and_new_vote(study, text, draft, outcome):
    t = study
    body, plan, path, side, code, members = compare(t)
    initial, _ = await advance(t, None, body, plan)
    offer = initial["progress"]["offer"]
    uid = initial["id"]
    issue = initial["progress"]["issue_id"]
    feedback = initial["trial"]["feedback"]
    samples = {s["key"][1]: s["inclusion"] for s in feedback["examples"]}
    assert set(samples) == {"0", "1", "2", "3"}
    for index, expected in enumerate(members):
        assert {k for k, pair in samples.items() if pair[index].get("left")} == expected
        population = expected if side == "总体" else set(samples)
        assert {k for k, pair in samples.items() if pair[index]["population"]} == population
        assert feedback["results"][index]["value"] == "2"

    vote = learning.Continue(revision=1, consent=body.consent, issue_id=issue, response="我选择第一项。",
                             scope=path, answer_kind="decision")
    first, receipt = await advance(t, uid, vote, selected(plan, 0))
    assert first["progress"]["can_submit"] and first["proposal"]["variants"] == offer["variants"][:1]
    await preview(t, first, True)

    field = path.split(".")[1]
    other, = [s for s in t.operands if not s.startswith(field + "=")]
    original = text.format(a=f"{side} {field}={code}", b=f"{side} {field}=other", field=field,
                           code=code, other=f"{side} {other}")
    change = learning.Continue(revision=2, consent=body.consent, scope=path, response=original,
                               answer_kind="correction")
    current, _ = await advance(t, uid, change, plan if draft is None else selected(plan, draft))
    ledger = current["knowledge"]
    old, new = ledger["answers"]
    allowed = outcome == "switch" and draft == 1
    await preview(t, current, allowed)
    assert await preview(t, first, False) == "stale_study"
    async with SessionLocal() as s:
        calls = len(t.wire.requests)
        history = await learning.respond(s, t.p, uid, receipt)
        assert history["historical"] and not history["progress"]["can_submit"]
        assert history["knowledge"] == first["knowledge"] and len(t.wire.requests) == calls
    assert current["progress"]["can_submit"] is allowed
    assert current["materials"][slice(*new["ref"][:2])] == original
    assert [x["current"] for x in ledger["excluded"]] == {
        "switch": [False, True], "withdraw": [False], "uncertain": [True],
    }[outcome], (old, new)
    assert unusable(ledger["answers"], old["ref"]) == (outcome != "uncertain")
    if outcome == "uncertain":
        assert old["state"] == "decision" and new["change"] == "unknown"
        assert not new["applies"] and "choice" not in new and "withdraws" not in new
        assert current["progress"]["issue_id"] == issue, ledger["issues"]
        assert current["progress"]["offer"] == offer
        confirm = learning.Continue(revision=3, consent=body.consent, issue_id=issue, scope=path,
                                    response="我确认第一项。", answer_kind="decision")
        restored, _ = await advance(t, uid, confirm, selected(plan, 0))
        assert restored["knowledge"]["answers"][-1]["confirms"] == 2
        assert restored["knowledge"]["answers"][0] == old
        assert restored["resources"]["used"]["interviews"] == 1
        assert restored["progress"]["can_submit"]
        await preview(t, restored, True)
        return
    assert new["issue_id"] == issue and new["interview"] == old["interview"]
    assert new["display"] == old["display"] and new["applies"] == [path] and old["until"] == 3
    if outcome == "withdraw":
        assert old["state"] == "withdrawn" and new["state"] == "withdrawal"
        assert new["withdraws"] == 2
        restore = learning.Continue(revision=3, consent=body.consent, issue_id=current["progress"]["issue_id"],
                                    response="我选择第二项。", scope=path, answer_kind="decision")
        current, _ = await advance(t, uid, restore, selected(plan, 1))
        assert current["knowledge"]["answers"][0]["state"] == "withdrawn"
        assert current["progress"]["can_submit"]
        await preview(t, current, True)
    else:
        assert new["replaces"] == 2 and old["state"] == "superseded"
        assert current["resources"]["used"]["interviews"] == 1
        assert current["materials"][slice(*new["basis"][:2])] == "改选第二项。"
        if not allowed:
            assert not current.get("trial")
            return
    last = current["knowledge"]["answers"][-1]
    assert last["state"] == "decision" and last["choice_id"] == offer["execution"][1]["id"]
    assert not decision_gaps(current)
    assert current["proposal"]["variants"] == offer["variants"][1:]
    result, = current["trial"]["feedback"]["results"]
    assert result["value"] == "2" and result["proof"]["complete"]

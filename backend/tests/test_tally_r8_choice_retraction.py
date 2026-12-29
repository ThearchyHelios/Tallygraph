"""Read-only replay, genuine membership contrasts and versioned supplements."""
import pytest

from app.db.base import new_id
from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning, agent, learning
from tests.m6_interviews import interview, single, wire  # noqa: F401
from tests.test_tally_r5_decision_study import _contrast, study  # noqa: F401


DOMAINS = [("basin", "gate", "lake", "sluice"), ("binding", "finish", "thread", "matte")]


def base():
    link = dict(day="stamp", keys=["serial"])
    return dict(name="记录数", unit="", axes={}, fact=dict(table="T1", **link), roster=dict(table="T2", **link))


async def begin(study, text, plan):
    flow, (x, y, a, b) = study
    first = await flow.begin(text, plan, {x: [a, a, "other", "other"], y: [b, "other", b, "other"]},
                             day="stamp", key="serial", tables=("records", "register"))
    requests = len(flow.transport.requests)
    async with flow.sessions() as session:
        assert await learning.begin(session, flow.actor, flow.body) == first.view
    assert len(flow.transport.requests) == requests
    return first


async def compare(study):
    flow, (x, y, a, b) = study
    if x == "basin":
        role, side, field, code, members = "population", "总体", x, a, ({"0", "1"}, {"2", "3"})
    else:
        role, side, field, code, members = "left", "第一输入", y, b, ({"0", "2"}, {"1", "3"})
    text, plan = _contrast(field, code, "other", role, base())
    first = await begin(study, text, plan)
    first.charge(1)
    first.contrast(role+".any[0].all[0]")
    samples = {s["key"][1]: s["inclusion"] for s in first.state["trial"]["feedback"]["examples"]}
    assert set(samples) == {"0", "1", "2", "3"}
    for index, expected in enumerate(members):
        assert {k for k, pair in samples.items() if pair[index].get("left")} == expected
        population = expected if role == "population" else set(samples)
        assert {k for k, pair in samples.items() if pair[index]["population"]} == population
        assert first.results[index]["value"] == "2"
        check_members(first.results[index], expected)
    return first, role+"."+field, side, code


def check_members(result, ids):
    proof = result["proof"]
    assert proof["complete"] and proof["expected"] == proof["observed"] == 4
    assert result["value"] == str(len(ids))
    assert result["inputs"]["left"]["members"] == digest(sorted(digest(["2033-07-09", n]) for n in ids))


async def advance(flow, before, text, plan, *, scope, kind="decision", addressed=True):
    body = flow.request(before, text, scope=scope, kind=kind,
                        issue_id=before.offer["issue_id"] if addressed else "").model_copy(update={"request_id": new_id()})
    uid = before.view["id"]
    flow.script(plan)
    with active_learning.without_hints():
        async with flow.sessions() as session:
            view = await learning.respond(session, flow.actor, uid, body)
    current = await flow.reload(view)
    assert current.events[:-1] == before.events
    assert current.state["source_log"] == before.state["source_log"]
    assert current.state["materials"] == before.state["materials"]
    assert not current.state["hint_receipt"]["enabled"]
    assert current.state["answers"] == [*before.state.get("answers", []), dict(
        kind="supplement", revision=body.revision+1, actor=flow.actor.user_id, response=text, scope=scope,
        answer_kind=kind, issue_id=body.issue_id, action=current.event["action_id"], prior_head=before.event["head"])]
    assert current.offer["version"] != before.offer["version"]
    requests = len(flow.transport.requests)
    async with flow.sessions() as session:
        assert await learning.respond(session, flow.actor, uid, body) == view
    assert len(flow.transport.requests) == requests
    return current, body


async def history(flow, prior, request=None):
    uid = prior.view["id"]
    calls = len(flow.transport.requests)
    async with flow.sessions() as session:
        with pytest.raises(Refusal) as stale:
            await learning.study(session, flow.actor, uid, prior.view["revision"])
        assert stale.value.code == "stale_study"
        historical = (await learning.respond(session, flow.actor, uid, request) if request else
                      await learning.begin(session, flow.actor, flow.body))
    assert historical["historical"] and not historical["progress"]["can_submit"]
    assert historical["progress"]["status"] == "history" and "registration" not in historical["progress"]
    for name in ("proposal", "trial", "locations", "materials", "answers", "source_log"):
        assert historical.get(name) == prior.state.get(name)
    assert len(flow.transport.requests) == calls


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
    flow, (x, y, a, b) = study
    initial, path, side, code = await compare(study)
    plan = flow.plan
    first, receipt = await advance(flow, initial, "我选择第一项。", single(plan, 0), scope=path)
    first.offered_only(initial, 0)
    field = path.split(".")[1]
    other = f"{y}={b}" if field == x else f"{x}={a}"
    original = text.format(a=f"{side} {field}={code}", b=f"{side} {field}=other", field=field,
                           code=code, other=f"{side} {other}")
    changed = plan if draft is None else single(plan, draft)
    current, _ = await advance(flow, first, original, changed, scope=path, kind="correction", addressed=False)
    current.charge(1)
    await history(flow, first, receipt)
    assert current.view["progress"]["effort"]["withdrawn"] == 0
    if draft is None:
        assert current.state["locations"] == initial.state["locations"]
        assert current.decisions[0]["question_id"] == initial.decisions[0]["question_id"]
    else:
        current.offered_only(initial, draft)
    if outcome == "uncertain":
        assert current.state["answers"][0] == first.state["answers"][0]
        await flow.stale(current, initial, "我确认第一项。", scope=path)
        repeated, _ = await advance(flow, current, "我确认第一项。", single(plan, 0), scope=path)
        repeated.offered_only(initial, 0)
        assert repeated.state["answers"][0] == first.state["answers"][0]
        repeated.charge(1)
    elif outcome == "withdraw":
        assert current.state["proposal"] == initial.state["proposal"]
        next_offer, _ = await advance(flow, current, "我选择第二项。", single(plan, 1), scope=path)
        next_offer.offered_only(initial, 1)
        assert next_offer.state["answers"][1]["response"] == original
        next_offer.charge(1)
    else:
        assert "改选第二项" in current.state["answers"][-1]["response"]
        # A proposal retaining the first predicate cannot carry a declaration
        # for the second predicate, regardless of the reply or equal totals.
        claim = dict(kind="condition", slot=path, op="eq", values=["other"], quote=plan["variants"][1]["quote"])
        qualified = dict(changed, grounding=dict(version=1, claims=[claim]))
        if draft == 1:
            verified = active_learning.candidate(current.state, qualified)
            assert verified["proposal"] == current.state["proposal"]
            assert current.results[0]["proof"]["membership"] != first.results[0]["proof"]["membership"]
        else:
            with pytest.raises(agent.Repair, match="引文声明"):
                active_learning.candidate(current.state, qualified)
            assert current.results[0]["proof"]["membership"] == first.results[0]["proof"]["membership"]
